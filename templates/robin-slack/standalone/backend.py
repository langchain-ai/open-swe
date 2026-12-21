"""The Robin backend's calls, answered in this deployment's own process.

Robin's graph asks its backend to plan each run and calls it as the run goes. This
deployment has no Robin backend, so it plans every run the same way here and answers
only the calls a run of that plan makes: preparing the turn, the run's reports, the
gateway credential, the shell guard and the run's skills. Anything else needs Robin's
backend, so it fails the call rather than pretending to have done it.
"""

import os
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from langgraph.config import get_config
from managed_deepagents.runtime import DEFAULT_DELETE_AFTER_STOP_SECONDS
from pydantic import JsonValue
from rt.backend import BackendCallError, RunContext
from rt.kinds import Graph
from runtime_api.catalog import (
    Catalog,
    MemoryScope,
    ModelSpec,
    RunModels,
    SandboxCreate,
    SandboxSpec,
)
from runtime_api.endpoint import API_PREFIX, Delivery, Handlers, UnknownEndpointError
from runtime_api.loop import (
    GATEWAY_CREDENTIAL,
    INBOX,
    INBOX_RECEIVED,
    PREPARE,
    Done,
    GatewayCredential,
    Inbox,
    InboxRead,
    InboxReceipt,
    Prepare,
    Prepared,
)
from runtime_api.models import DEFAULT_MODEL_EFFORT, chosen_model, model_supports_effort
from runtime_api.operations import CHECK_SHELL, RunRequest, ShellCheck, ShellVerdict
from runtime_api.reports import REPORTS, Reports, ReportsTaken
from runtime_api.skills import SKILLS, RunSkills, SkillsRequest

from standalone.agent_name import agent_name

_PROMPT: Final = Path(__file__).with_name("system.md")
_DEFAULT_DEPLOYMENT_MODEL_ID: Final = "langsmith:moonshotai/kimi-k3"
# Reports with nothing for a backend to do here: the thread's checkpoints hold the
# transcript, and a run that hits its step limit already says so in its final message,
# which MDA posts to Slack. Any other report asks a backend to act (tell the person their
# sandbox is gone, settle a review), so it is refused, not acknowledged as done.
_TAKEN: Final = frozenset(
    {
        "run_started",
        "tool_started",
        "tool_result",
        "model_result",
        "inbox_received",
        "model_failed",
        "run_ended",
        "step_limit_reached",
    }
)
_MAX_RUN_CONTEXTS: Final = 4096
# The sandbox Robin's backend creates for a thread by default, without its image.
_SANDBOX: Final = SandboxSpec(
    create=SandboxCreate(
        fs_capacity_bytes=128 * 1024**3,
        vcpus=4,
        mem_bytes=16 * 1024**3,
        idle_ttl_seconds=2 * 60 * 60,
        delete_after_stop_seconds=DEFAULT_DELETE_AFTER_STOP_SECONDS,
        env_vars={"GH_TOKEN": "proxy-injected"},
    ),
    recreate_if_missing=True,
)


def introduction(agent_name: str) -> str:
    return f"You are {agent_name}, your team's agent in Slack."


class StandaloneBackend:
    """What Robin's backend would answer this deployment's runs, from this process alone."""

    def __init__(self, system_prompt: str) -> None:
        self._system_prompt = system_prompt
        model = self._deployment_model()
        self.models: Final = RunModels(model=model, subagent_model=model)
        self._catalog = Catalog(
            models=self.models,
            sandbox=_SANDBOX,
            # Neither repository is named, so no Hub skills mount; the deployment's own do.
            skills=RunSkills(),
            tool_mode="traditional",
            trace_metadata={"origin": "slack"},
        )
        self._contexts: OrderedDict[str, RunContext] = OrderedDict()
        self._contexts_lock = threading.Lock()
        self._scopes: OrderedDict[str, MemoryScope] = OrderedDict()
        self._scopes_lock = threading.Lock()
        self._handlers: Handlers[None] = Handlers()
        self._handlers.serve(PREPARE, self._prepare)
        self._handlers.serve(INBOX, self._inbox)
        self._handlers.serve(INBOX_RECEIVED, self._done)
        self._handlers.serve(REPORTS, self._reports)
        self._handlers.serve(GATEWAY_CREDENTIAL, self._gateway_credential)
        self._handlers.serve(CHECK_SHELL, self._check_shell)
        self._handlers.serve(SKILLS, self._skills)

    @classmethod
    def from_files(cls) -> StandaloneBackend:
        prompt = _PROMPT.read_text(encoding="utf-8").strip()
        return cls(f"{introduction(agent_name())}\n{prompt}")

    def catalog(self, graph: Graph) -> Catalog:
        if graph != "agent":
            raise BackendCallError(f"This deployment plays only Robin's agent, not {graph!r}")
        key = self._run_id()
        with self._scopes_lock:
            scope = self._scopes.get(key) if key else None
        return self._catalog.model_copy(update={"memory": scope})

    def set_memory_scope(self, scope: MemoryScope) -> None:
        key = self._run_id()
        if not key:
            return
        with self._scopes_lock:
            self._scopes.pop(key, None)
            self._scopes[key] = scope
            while len(self._scopes) > _MAX_RUN_CONTEXTS:
                self._scopes.popitem(last=False)

    @staticmethod
    def _run_id() -> str | None:
        try:
            config = get_config()
        except RuntimeError:
            return None
        configurable = config.get("configurable") or {}
        run_id = configurable.get("run_id") or config.get("metadata", {}).get("run_id")
        return str(run_id) if run_id else None

    def run_context(self) -> RunContext:
        """The default run context of the run in progress, the same one for the whole run."""
        key = self._run_id()
        if not key:
            raise BackendCallError("This run has no run_id to keep its run context under")
        with self._contexts_lock:
            context = self._contexts.pop(key, None) or RunContext()
            self._contexts[key] = context
            while len(self._contexts) > _MAX_RUN_CONTEXTS:
                self._contexts.popitem(last=False)
        return context

    async def post(
        self,
        path: str,
        body: dict[str, JsonValue],
        *,
        timeout: float,
        delivery: Delivery,
        headers: Mapping[str, str] | None = None,
    ) -> JsonValue:
        name = path.removeprefix(API_PREFIX)
        try:
            return await self._handlers.dispatch(name, None, body)
        except UnknownEndpointError as exc:
            raise BackendCallError(
                f"{name} needs Robin's backend, which this deployment has none of"
            ) from exc

    async def _prepare(self, _context: None, _request: Prepare) -> Prepared:
        return Prepared(update={"rendered_system_prompt": self._system_prompt})

    @staticmethod
    def _deployment_model() -> ModelSpec:
        """The model `MODEL_ID` names for every run, or the default one."""
        model_id = os.environ.get("MODEL_ID", "").strip() or _DEFAULT_DEPLOYMENT_MODEL_ID
        effort = (
            DEFAULT_MODEL_EFFORT if model_supports_effort(model_id, DEFAULT_MODEL_EFFORT) else None
        )
        return chosen_model(model_id, effort)

    @staticmethod
    async def _inbox(_context: None, _request: InboxRead) -> Inbox:
        # Follow-ups reach the run through MDA's own steering, not a backend's queue.
        return Inbox()

    @staticmethod
    async def _done(_context: None, _request: InboxReceipt) -> Done:
        return Done()

    @staticmethod
    async def _reports(_context: None, request: Reports) -> ReportsTaken:
        replies: list[dict[str, JsonValue]] = []
        for item in request.items:
            if item.endpoint not in _TAKEN:
                return ReportsTaken(
                    replies=replies, refused=f"{item.endpoint} needs Robin's backend"
                )
            replies.append({})
        return ReportsTaken(replies=replies)

    @staticmethod
    async def _gateway_credential(_context: None, _request: RunRequest) -> GatewayCredential:
        # Models are called on this deployment's own LangSmith key.
        return GatewayCredential()

    @staticmethod
    async def _check_shell(_context: None, request: ShellCheck) -> ShellVerdict:
        # The sandbox holds no credential of anyone's to guard.
        return ShellVerdict(allowed=True)

    @staticmethod
    async def _skills(_context: None, _request: SkillsRequest) -> RunSkills:
        return RunSkills()
