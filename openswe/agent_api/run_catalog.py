"""The catalog MDA builds a run from, and the settings its later calls read from its token.

Both are resolved once, as the backend starts the run, from what only the backend holds:
the run's kind resolves its tools, models, subagents and loop rules (``RunKind.catalog``),
and the backend adds the sandbox MDA keeps for the thread and a grant of each operation. The catalog lists every tool but the run's integrations, which
the context names only: every tool is kept by digest (``run_tool_sets``), which
``tool_specs``, ``tool_set`` and ``resolve_tool`` read.
"""

import asyncio
import hashlib
import logging
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from time import perf_counter
from typing import Final
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import JsonValue, TypeAdapter
from pydantic_core import to_json
from runtime_api.catalog import (
    SEARCH_TOOLS,
    Catalog,
    FilesSpec,
    ModelSpec,
    RunModels,
    SandboxSpec,
    SubagentSpec,
    ToolSpec,
)
from runtime_api.models import FallbackModels, model_spec
from runtime_api.skills import RunSkills
from runtime_api.slack import AUTOMATIC_TURN

from openswe.agent_api.connections import operation_connections
from openswe.agent_api.git_metadata import trace_actor
from openswe.agent_api.memory_scope import RunMemoryScope
from openswe.agent_api.operations import Injections
from openswe.agent_api.run_kinds import RunKind
from openswe.agent_api.run_sandbox import RunSandbox
from openswe.agent_api.runs import run_config
from openswe.agent_api.tokens import AGENT_TURN_KEY, AgentTurnSettings, RemoteRun, RunSettings
from openswe.agent_api.tool_set_build import ToolSetBuild
from openswe.agent_api.tool_sets import ToolSet
from openswe.dashboard.profiles import get_profile
from openswe.dashboard.settings import Settings
from openswe.dashboard.settings_cache import cached_settings
from openswe.dispatch import COMPLETION_WEBHOOK_URL
from openswe.execution import ExecutionProfile
from openswe.mcp.runtime import MCPTools
from openswe.middleware.plugin_chat import PluginChatTools
from openswe.prompts import common_prompt, prompt
from openswe.run_config import RunConfig
from openswe.sandboxes.tool_models import ToolDescription
from openswe.sandboxes.tool_runtime import ModelChoice, ToolSurface
from openswe.server import (
    DEEP_AGENT_TOOL_NAMES,
    DIRECT_IN_CODE_ARM,
    call_seconds,
    callable_from_code,
    code_name,
    code_only,
    direct_and_from_code,
    runs_last,
    runtime_runs,
)
from openswe.threads.access import agent_version_metadata
from openswe.trace_metadata import RunOrigin, TraceVisibility
from openswe.users import User
from openswe.utils.json_types import thread_metadata
from openswe.utils.startup_trace import apm_span
from openswe.utils.thread_reads import read_thread, shared_thread_reads

logger = logging.getLogger(__name__)

# The model a person picked, which the planner records on the run's config.
# Run metadata copied onto the trace: the model its person picked, and whether it is a
# proactive check-in (``started`` or ``checking_in``).
_RUN_TRACE_KEYS: Final = ("user_model_choice", "user_effort_choice", "proactive_review")
# MDA's own deep agent runs subagents and code.
_SYNC_SUBAGENT_TOOL: Final = "task"
_MDA_TOOLS: Final = frozenset({_SYNC_SUBAGENT_TOOL, "eval"})
# deepagents' async subagent tools. Open SWE launches a task worker with the first,
# wherever the thread may delegate; its task tools track the worker from then on.
_LAUNCH_WORKER_TOOL: Final = "start_async_task"
_ASYNC_TASK_TOOLS: Final = frozenset(
    {
        _LAUNCH_WORKER_TOOL,
        "check_async_task",
        "update_async_task",
        "cancel_async_task",
        "list_async_tasks",
    }
)
# Tools the model labels each call of, for the dashboard to show in place of a bare name.
_DESCRIBED_TOOLS: Final = ("eval",)
# The file and shell tools MDA's own filesystem middleware gives the run.
_FILE_TOOLS: Final = frozenset(DEEP_AGENT_TOOL_NAMES) - _MDA_TOOLS

_json_object = TypeAdapter(dict[str, JsonValue])
_optional_flag = TypeAdapter(bool | None)
_TRACE_FLAGS: Final = (
    "review_draft_prs",
    "implementation_walkthrough_enabled",
    "concise_walkthrough_enabled",
    "pr_summaries",
    "model_selection_enabled",
    "slack_follow_up_suggestions",
)


@dataclass(frozen=True)
class RunStart:
    """What the backend resolves for a run as it starts it."""

    catalog: Catalog
    settings: RunSettings


# Each tool's spec as last built, least recently used first, so a start that offers the
# same tools hands ``ToolSet`` the same specs and finds their digest already worked out.
# A person's own integrations come to several hundred specs of about 12 KB each, so this
# holds about 25 people's at once, in about 200 MB.
_SPEC_CACHE: Final[OrderedDict[tuple[object, ...], ToolSpec]] = OrderedDict()
_SPEC_CACHE_LIMIT: Final = 16_384


class RunCatalog:
    """A run's catalog as its kind resolves it, before MDA starts the run."""

    def __init__(
        self,
        kind: RunKind,
        run: RemoteRun,
        surface: ToolSurface,
        config: RunnableConfig,
        execution: ExecutionProfile | None = None,
        visibility: str | None = None,
        fallbacks: FallbackModels | None = None,
        defaults: Settings | None = None,
        sandbox_task: asyncio.Task[SandboxSpec] | None = None,
        skills_task: asyncio.Task[RunSkills | None] | None = None,
    ) -> None:
        self.kind = kind
        self.run = run
        self.surface = surface
        self.config = config
        self.execution = execution
        self.visibility = visibility
        # Each provider's backup model, from the defaults the run started on.
        self.fallbacks = fallbacks if fallbacks is not None else Settings({}).fallbacks
        self.defaults = defaults
        self._sandbox_task = sandbox_task
        self._skills_task = skills_task
        self.feature_flags: dict[str, JsonValue] = {}
        self.tool_set_build = ToolSetBuild()

    @staticmethod
    async def _resolve_skills(kind: RunKind, config: RunnableConfig) -> RunSkills | None:
        try:
            return await (await kind.skills(config)).listed()
        except Exception:
            logger.warning("Could not resolve run skill repositories at start", exc_info=True)
            return None

    @classmethod
    async def of(cls, kind: RunKind, run: RemoteRun) -> RunCatalog:
        # Resolved from the run as dispatch stamped it, never from the settings it decides.
        config = run_config(run, settled=False)
        with apm_span("start_run.catalog.execution", {}):
            current_execution = ExecutionProfile.current()
            current_defaults = Settings.current()
            if current_execution is None and current_defaults is None:
                execution, defaults = await asyncio.gather(
                    ExecutionProfile.resolve(),
                    cached_settings(),
                )
            else:
                execution = (
                    current_execution
                    if current_execution is not None
                    else await ExecutionProfile.resolve()
                )
                defaults = (
                    current_defaults if current_defaults is not None else await cached_settings()
                )
            if kind.reviews:
                execution = execution.for_review_thread()
            config["configurable"] = {
                **(config.get("configurable") or {}),
                "execution": await execution.keep(),
            }
        surface = ToolSurface()
        # The kind's lookups consult the thread's ownership and access many times over.
        with ExecutionProfile.bind(execution), defaults.bind():
            async with shared_thread_reads():
                # Sandbox and skills only need the thread/config/execution already resolved above,
                # so overlap them with ``kind.catalog`` instead of running them serially after it.
                sandbox_task = asyncio.create_task(RunSandbox(config, reviews=kind.reviews).spec())
                skills_task = asyncio.create_task(cls._resolve_skills(kind, config))
                try:
                    with apm_span("start_run.catalog.kind", {}):
                        await kind.catalog(config, surface)
                    with apm_span("start_run.catalog.prepare", {}):
                        await surface.prepare()
                    with apm_span("start_run.catalog.visibility", {}):
                        visibility = await cls.thread_visibility(run.thread_id)
                    catalog = cls(
                        kind,
                        run,
                        surface,
                        config,
                        execution,
                        visibility,
                        defaults.fallbacks,
                        defaults,
                        sandbox_task=sandbox_task,
                        skills_task=skills_task,
                    )
                    try:
                        catalog.feature_flags = await catalog._feature_flags()
                    except Exception:
                        logger.warning("Could not snapshot run feature flags", exc_info=True)
                except BaseException:
                    sandbox_task.cancel()
                    skills_task.cancel()
                    await asyncio.gather(sandbox_task, skills_task, return_exceptions=True)
                    raise
        return catalog

    @staticmethod
    async def thread_visibility(thread_id: str) -> str | None:
        """Whether the run's thread is ``public`` or ``private``, so traces split by it.

        A thread that names none is public, as everywhere else that checks it; one that
        can't be read keeps the visibility the run's start stamped (``MdaRuntime.trace_access``).
        """
        try:
            thread = await read_thread(thread_id)
        except LookupError:
            logger.warning(
                "Run trace has no visibility: its thread is not indexed",
                extra={"thread_id": thread_id},
                exc_info=True,
            )
            return None
        return TraceVisibility.of(thread_metadata(thread)).value

    async def start(self) -> RunStart:
        """What MDA builds the run from, and the settings its calls read."""
        from contextlib import nullcontext

        with (
            ExecutionProfile.bind(self.execution),
            self.defaults.bind() if self.defaults is not None else nullcontext(),
        ):
            tools, catalog = await asyncio.gather(self._keep_tool_set(), self.granted())
            settings = self.settings().model_copy(update={"tools": tools, "mcp_targets": True})
        return RunStart(catalog=catalog.model_copy(update={"tool_set": tools}), settings=settings)

    async def _keep_tool_set(self) -> str:
        build = self.tool_set_build
        tags: dict[str, float | int | str] = {}
        with apm_span("start_run.catalog.tool_set", tags):
            try:
                # Nothing awaits from here to the digest lookup that ``keep`` starts with.
                with build.blocking():
                    tool_set = self.tool_set()
                return await tool_set.keep(build)
            finally:
                tags.update(build.tags())

    def _backend_tools(self) -> dict[str, BaseTool]:
        return {name: tool for name, tool in self.surface.tools.items() if name not in _MDA_TOOLS}

    def _unoffered_delegation_tools(self) -> frozenset[str]:
        if self.surface.delegates:
            # A coordinator delegates only through its workers: no synchronous subagents,
            # not even the general-purpose one deepagents adds to any agent without them.
            return (_ASYNC_TASK_TOOLS - {_LAUNCH_WORKER_TOOL}) | {_SYNC_SUBAGENT_TOOL}
        return _ASYNC_TASK_TOOLS

    def _excluded(self) -> frozenset[str]:
        return (
            frozenset((self.surface.excluded - _MDA_TOOLS) | self._unoffered_delegation_tools())
            - self.surface.disabled()
        )

    @cached_property
    def _client_tools(self) -> frozenset[str]:
        """The tools the run's client answers itself, in a later run, so never from code."""
        client = PluginChatTools.of_run(RunConfig.from_config(self.config), self.run.thread_id)
        return frozenset(tool.name for tool in client.tools) if client is not None else frozenset()

    @cached_property
    def _specs(self) -> list[ToolSpec]:
        surface = self.surface
        tools = {
            **{name: surface.always_offered[name] for name in surface.disabled()},
            **self._backend_tools(),
        }
        build = self.tool_set_build
        with build.step("describe"):
            descriptions = surface.catalog()
        with build.step("specs"):
            return self.specs_for(
                tools,
                descriptions,
                self.config,
                from_code=surface.tool_mode != "traditional",
                clients=self._client_tools,
                build=build,
            )

    @staticmethod
    def specs_for(
        tools: Mapping[str, BaseTool],
        descriptions: Sequence[ToolDescription],
        config: RunnableConfig,
        *,
        from_code: bool,
        clients: frozenset[str] = frozenset(),
        build: ToolSetBuild | None = None,
    ) -> list[ToolSpec]:
        specs: list[ToolSpec] = []
        mcp = hits = 0
        injecting = building = 0.0
        for described in descriptions:
            tool = tools.get(described.name)
            if tool is None:
                continue
            connections = operation_connections(described.name, config)
            conn_key = tuple(connections)
            target = MCPTools.target(tool)
            is_client = described.name in clients
            if target is not None:
                mcp += 1
            # An MCP tool is built again for every start, so its spec is kept by what the
            # spec is made from: the rest of the key and its function's code, which takes
            # the remote arguments alone and so injects the same for every tool that
            # shares it. The target names whose connection the tool calls. The schema is
            # compared as JSON text: equal Python values can differ there (``0``, ``false``).
            code = None if target is None else Injections.code(tool)
            schema = hashlib.blake2b(to_json(described.parameters), digest_size=16).digest()
            cache_key = (
                id(tool) if code is None else code,
                described.name,
                described.description,
                from_code,
                is_client,
                conn_key,
                target,
                schema,
            )
            cached = _SPEC_CACHE.get(cache_key)
            if cached is not None:
                _SPEC_CACHE.move_to_end(cache_key)
                specs.append(cached)
                hits += 1
                continue
            started = perf_counter()
            injections = Injections.of(tool)
            injected = perf_counter()
            spec = ToolSpec(
                name=described.name,
                description=described.description,
                parameters=described.parameters,
                reads=injections.reads,
                reads_all=injections.reads_all,
                message_view=injections.message_view,
                code_name=code_name(described.name) if from_code and not is_client else None,
                seconds=call_seconds(described.name),
                connections=connections,
                mcp_target=target,
                runtime_runs=not is_client and runtime_runs(described.name),
                runs_last=runs_last(described.name),
            )
            injecting += injected - started
            building += perf_counter() - injected
            _SPEC_CACHE[cache_key] = spec
            while len(_SPEC_CACHE) > _SPEC_CACHE_LIMIT:
                _SPEC_CACHE.popitem(last=False)
            specs.append(spec)
        if build is not None:
            build.counted("tools", len(specs))
            build.counted("mcp_tools", mcp)
            build.counted("spec_cache_hits", hits)
            build.counted("spec_cache_misses", len(specs) - hits)
            build.took("specs_injections", injecting)
            build.took("specs_construct", building)
        return specs

    def tool_set(self) -> ToolSet:
        """Every tool the run may call, which the backend keeps for the run to read."""
        return ToolSet(self._specs, self._excluded())

    def models(self) -> RunModels:
        models = self.surface.models
        if models is None:
            raise RuntimeError("Starting the run picked no models")

        # Carried in ``fallback_models`` too, so a model the runtime picks itself follows suit.
        fallbacks = self.fallbacks if models.falls_back else FallbackModels.none()

        def spec(choice: ModelChoice) -> ModelSpec:
            return model_spec(
                choice.model_id,
                choice.kwargs,
                fallbacks=fallbacks,
                reasoning_effort=choice.reasoning_effort,
            )

        return RunModels(
            model=spec(models.main),
            subagent_model=spec(models.subagent),
            routes={route: spec(choice) for route, choice in models.routes.items()},
            vision=None if models.vision is None else spec(models.vision),
            fallback_models=dict(fallbacks.chosen),
            fallback_model_id=fallbacks.deployment,
            fallback_reasoning_efforts=dict(fallbacks.reasoning_efforts),
            requested_falls_back=models.requested_falls_back,
        )

    def build(self) -> Catalog:
        surface = self.surface
        disabled = surface.disabled()
        tools = {**dict.fromkeys(disabled), **self._backend_tools()}
        excluded = self._excluded()
        # Called from MDA's code mode, never offered to the model as schemas. A client's
        # tool answers in a later run, so the model calls it directly.
        from_code_only = {
            name
            for name in tools.keys() - excluded - self._client_tools
            if code_only(name) and (surface.code_mode or name in surface.integration_names)
        }
        # Integrations stay on the backend, which finds them for the run's search and its
        # code mode: listing hundreds of them would put about a megabyte in every run's
        # context. The run's own tools stay listed, so the model knows them unsearched. One
        # whose name code cannot call is withheld too, and called directly after a search.
        withheld = {
            name
            for name in tools.keys() - excluded
            if name in surface.integration_names and not direct_and_from_code(name)
        }
        turn = self.agent_turn
        pending = turn is not None and turn.mcp_pending
        searches = surface.code_mode or surface.mcp_search or bool(withheld)
        offered = tools.keys() | _FILE_TOOLS | ({SEARCH_TOOLS} if searches else set())
        # Code mode calls tools past the model's list, so what the run excludes stays out.
        from_code = offered - excluded - self._client_tools if surface.code_mode else frozenset()
        if surface.tool_mode == "code":
            from_code_only = {
                name
                for name in from_code
                if callable_from_code(name) and name not in DIRECT_IN_CODE_ARM
            }
        elif surface.tool_mode == "traditional":
            from_code_only = set()
        return Catalog(
            tool_mode=None if surface.tool_mode == "default" else surface.tool_mode,
            operations=[spec for spec in self._specs if spec.name not in withheld],
            mcp_servers=list(surface.mcp_servers),
            subagents=[
                SubagentSpec(
                    name=subagent.name,
                    description=subagent.description,
                    system_prompt=common_prompt(subagent.system_prompt),
                    tools=None
                    if subagent.tools is None
                    else [name for name in subagent.tools if name in offered],
                )
                for subagent in (() if surface.delegates else surface.subagents)
            ],
            models=self.models(),
            excluded=sorted(excluded),
            code_only=sorted(from_code_only - withheld),
            # Offered to the model, and callable from MDA's code mode too.
            also_from_code=sorted(
                name for name in from_code - from_code_only if direct_and_from_code(name)
            ),
            disabled=sorted(disabled),
            described={name: prompt("tools/display-description") for name in _DESCRIBED_TOOLS},
            files=FilesSpec(
                checks=list(surface.file_checks),
            ),
            browser=surface.browser,
            browser_offered=surface.browser_offered,
            worker_webhook=COMPLETION_WEBHOOK_URL if surface.delegates else None,
            skill_sources=list(surface.skill_sources),
            inbox=surface.inbox,
            loop=surface.loop.model_copy(
                update={
                    "deployment_prompt": common_prompt(),
                    "hidden_tools": sorted(set(surface.loop.hidden_tools) - disabled),
                }
            ),
            search_tools=searches,
            mcp_pending=pending,
            search_tools_description=prompt(
                "tools/search_tools_traditional"
                if surface.tool_mode == "traditional"
                else f"tools/{SEARCH_TOOLS}"
            )
            if searches
            else None,
            model_call_limit=surface.model_call_limit,
        )

    async def _feature_flags(self) -> dict[str, JsonValue]:
        """Allowlisted effective defaults and actor opt-ins observed at catalog creation."""
        defaults = await cached_settings()
        cfg = RunConfig.from_config(self.config)
        mode = defaults.get("slack_bot_trigger_mode")
        snapshot: dict[str, JsonValue] = {
            "instance": {
                **{name: defaults.get(name) is True for name in _TRACE_FLAGS},
                "review_trace_links": defaults.review_trace_links_enabled,
                "model_routing_enabled": defaults.model_routing_enabled,
                "model_routing_split": defaults.model_routing_split,
                "fable_enabled": defaults.fable_enabled,
                "expedited_review_enabled": defaults.expedited_review_enabled,
                "baby_sit_on_auto_merge_enabled": defaults.baby_sit_on_auto_merge_enabled,
                "human_review_auto_merge_enabled": defaults.human_review_auto_merge_enabled,
                "slack_bot_trigger_mode": mode if mode in {"true", "false"} else "mentions",
            },
            "run": {"personal_settings_tools_enabled": cfg.personal_settings_tools_enabled},
        }
        try:
            metadata = thread_metadata(await read_thread(self.run.thread_id))
        except Exception:
            logger.warning("Could not resolve personal flag trace audience", exc_info=True)
            return snapshot
        if (
            metadata.get("visibility") != "private"
            or metadata.get("owner_type") != "user"
            or not metadata.get("owner_user_id")
        ):
            return snapshot
        turn = self.settings().agent
        if turn is not None:
            person = await User.get(turn.profile_user_id) if turn.profile_user_id else None
        elif cfg.user_id:
            person = await User.get(UUID(cfg.user_id))
        else:
            person = await User.for_login("github", cfg.github_login) if cfg.github_login else None
        if person is not None and str(person.id) == metadata["owner_user_id"]:
            preferences = person.typed_preferences
            profile = await get_profile(cfg.github_login) if cfg.github_login else None
            snapshot["personal"] = {
                "concierge_mode": preferences.concierge_mode,
                "experimental_proactivity": preferences.experimental_proactivity,
                "experimental_background_callbacks": bool(
                    profile
                    and _optional_flag.validate_python(
                        profile.get("experimental_background_callbacks")
                    )
                ),
            }
        return snapshot

    async def _pre_prepare(self, catalog: Catalog) -> dict[str, JsonValue] | None:
        """Ready an eligible follow-up agent turn during ``start_run`` so MDA skips ``/agent-api/prepare``."""
        if (
            self.kind.assistant_id != "agent"
            or self.agent_turn is None
            or AUTOMATIC_TURN in self.run.metadata
        ):
            return None
        from openswe.server import PrepareAgentRunMiddleware

        return await PrepareAgentRunMiddleware.pre_prepare(
            self.config, self.agent_turn, catalog.inbox
        )

    async def granted(self) -> Catalog:
        """The catalog, with who the run acts for, the sandbox MDA creates for it, and the
        grant of each operation to the run."""
        with apm_span("start_run.catalog.build", {}):
            catalog = self.build()

        async def _safe_pre_prepare() -> dict[str, JsonValue] | None:
            try:
                return await self._pre_prepare(catalog)
            except Exception:
                logger.warning("Pre-preparing turn failed; MDA will call prepare", exc_info=True)
                return None

        with apm_span("start_run.catalog.sandbox", {}):
            if self._sandbox_task is not None and self._skills_task is not None:
                spec, run_skills, pre_prepared = await asyncio.gather(
                    self._sandbox_task, self._skills_task, _safe_pre_prepare()
                )
            else:
                run_sandbox = RunSandbox(self.config, reviews=self.kind.reviews)
                spec, run_skills, pre_prepared = await asyncio.gather(
                    run_sandbox.spec(),
                    self._resolve_skills(self.kind, self.config),
                    _safe_pre_prepare(),
                )
        if not spec.bind_after_prepare or spec.external:
            pre_prepared = None
        metadata = self.config.get("metadata") or {}
        keeps_memory = spec.create.extra_fields.get("preserve_memory_on_stop")
        return catalog.model_copy(
            update={
                "trace_metadata": {
                    **trace_actor(self.config, reviews=self.kind.reviews),
                    **({"feature_flags": self.feature_flags} if self.feature_flags else {}),
                    "origin": RunOrigin.resolve(
                        metadata.get("origin"),
                        inherited=self.run.configurable.get("origin"),
                        fallback=self.run.configurable.get("source"),
                    ).value,
                    **agent_version_metadata(),
                    **(
                        {"tool_mode_experiment": "v3", "tool_mode": self.surface.tool_mode}
                        if self.surface.tool_mode
                        else {}
                    ),
                    **{key: metadata[key] for key in _RUN_TRACE_KEYS if key in metadata},
                    **({"visibility": self.visibility} if self.visibility else {}),
                    # The tags' values again, so traces group by them too.
                    "model_routing": catalog.loop.routing_arm,
                    **(
                        {"model_experiment": catalog.loop.model_experiment}
                        if catalog.loop.model_experiment
                        else {}
                    ),
                    # What the thread's sandbox was created to do with its memory at a stop,
                    # so runs that wake it group by it.
                    **(
                        {"sandbox_memory_on_stop": "preserved" if keeps_memory else "discarded"}
                        if isinstance(keeps_memory, bool)
                        else {}
                    ),
                },
                "trace_tags": [
                    *catalog.loop.trace_tags,
                    *([f"tool_mode:{self.surface.tool_mode}"] if self.surface.tool_mode else []),
                ],
                "sandbox": spec,
                "skills": run_skills,
                "prepared": pre_prepared,
                "memory": RunMemoryScope.for_run(self.config),
                "operations": [
                    operation.model_copy(
                        update={
                            "grant": None
                            if operation.name in catalog.disabled
                            else self.run.grant(operation.name, operation.mcp_target)
                        }
                    )
                    for operation in catalog.operations
                ],
            }
        )

    @cached_property
    def agent_turn(self) -> AgentTurnSettings | None:
        configurable = self.config.get("configurable") or {}
        turn = configurable.get(AGENT_TURN_KEY)
        return None if turn is None else AgentTurnSettings.model_validate(turn)

    def settings(self) -> RunSettings:
        """What starting the run decided, which its later calls read from its token."""
        cfg = RunConfig.from_config(self.config)
        configurable = self.config.get("configurable") or {}
        slack_thread = configurable.get("slack_thread")
        return RunSettings(
            source=cfg.source,
            execution=cfg.execution,
            draft_prs=cfg.draft_prs,
            model_id=cfg.resolved_agent_model_id,
            effort=cfg.resolved_agent_effort,
            agent=self.agent_turn,
            slack_thread=_json_object.validate_python(slack_thread)
            if cfg.source == "incidents_agent" and isinstance(slack_thread, Mapping)
            else None,
            disabled_tools=sorted(self.surface.disabled()),
        )
