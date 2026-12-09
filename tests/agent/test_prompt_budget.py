"""Character budgets for the prompt a baseline agent run sends, per section.

The prompt grows a sentence at a time, and nobody notices until a run costs more. This
test renders what Robin's backend contributes to a fixed baseline run's context and
holds each named section, each group and the whole to ``prompt_budget.json``.

The baseline is a new, private dashboard (web) thread with no repository, on the code
tool mode, once for a non-admin and once for an admin. Each is measured in four groups:

- ``system``: the system prompt ``construct_system_prompt`` renders, one section per
  ``#``-``###`` heading.
- ``context``: the run's dynamic-context blocks (``environment``, ``source``,
  ``task-role``), one section per block id and heading.
- ``code_tools``: the ``tools`` namespace reference code mode lists, one section per tool
  plus the reference's preamble.
- ``native_tools``: the backend's tools offered to the model as schemas, one section per
  tool, as the OpenAI-format JSON the provider receives.

Left out is what varies by deployment, organization or person (agent and user memory,
skills, Robin-wide execution instructions, the person card, recent threads) and what MDA's
runtime adds itself (its header, the interpreter and memory-policy sections, and its own
tools such as ``eval`` and ``read_file``).

The unit is characters, so no tokenizer is needed: at roughly 3.8 characters per token, a
1,000-character section costs about 260 tokens on every model call.

Anything may exceed its budget by the file's ``headroom`` (5%) or ``headroom_chars`` (200,
about 50 tokens), whichever is larger, before the test fails, so a one-word edit to a small
section doesn't need a budget bump; a section without a budget fails outright. To accept growth, or to lower budgets after
trimming a section, rewrite the file and commit its diff::

    make prompt-budget

It plans the run's tool catalog against PostgreSQL, so, like every ``registry_db`` test, it
needs ``TEST_ANALYTICS_POSTGRES_URI`` (see ``docs/DEVELOPMENT.md``); CI's unit tests set it.
"""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_quickjs._ptc import render_ptc_prompt
from langgraph.graph.state import RunnableConfig
from langgraph.types import Command
from pydantic import BaseModel
from runtime_api.catalog import Catalog, ToolSpec

from openswe.agent_api.agent import AgentKind
from openswe.agent_api.run_catalog import RunCatalog
from openswe.agent_api.tokens import RemoteRun
from openswe.dashboard.settings import Settings
from openswe.mcp.runtime import MCPTools
from openswe.middleware.task_coordination import TaskCoordinationMiddleware
from openswe.prompt import TurnContext, construct_system_prompt
from openswe.sandboxes.state import SANDBOX_BACKENDS
from openswe.sandboxes.tool_runtime import ToolSurface
from openswe.threads import index
from openswe.threads.index import IndexedThread
from openswe.utils import thread_reads
from tests.conftest import ThreadStoreOverClient
from tests.support.models import TestModels

BUDGET_PATH = Path(__file__).with_name("prompt_budget.json")
UPDATE_ENV = "UPDATE_PROMPT_BUDGET"
CHARS_PER_TOKEN = 3.8


class Measure(BaseModel):
    """Characters in a prompt: the whole, each group, and each group's sections."""

    total: int
    groups: dict[str, int]
    sections: dict[str, dict[str, int]]

    _HEADING: ClassVar[re.Pattern[str]] = re.compile(r"^#{1,3} +(.+?)\s*$")
    _FENCE: ClassVar[re.Pattern[str]] = re.compile(r"^\s*(```|~~~)")
    _BLOCK: ClassVar[re.Pattern[str]] = re.compile(
        r'^<dynamic-context kind="run" id="([^"]+)"><!\[CDATA\[\n(.*)\n\]\]></dynamic-context>$',
        re.S,
    )
    _TOOL_BLOCK: ClassVar[re.Pattern[str]] = re.compile(
        r"^/\*\* .*?\*/\ntools\.([A-Za-z_$][\w$]*)\(", re.S
    )

    @classmethod
    def of(cls, groups: dict[str, dict[str, int]]) -> Measure:
        return cls(
            total=sum(sum(sections.values()) for sections in groups.values()),
            groups={name: sum(sections.values()) for name, sections in groups.items()},
            sections={name: dict(sorted(sections.items())) for name, sections in groups.items()},
        )

    @classmethod
    def headings(cls, text: str, prefix: str = "") -> dict[str, int]:
        """Characters under each heading of ``text``, keyed by the heading's text.

        Text before the first heading is ``(preamble)``; a repeated heading is numbered.
        Headings inside fenced code are content, not sections.
        """
        sections: dict[str, int] = {}
        name, size, fenced = "(preamble)", 0, False

        def close() -> None:
            if size or name != "(preamble)":
                key, n = f"{prefix}{name}", 2
                while key in sections:
                    key, n = f"{prefix}{name} ({n})", n + 1
                sections[key] = size

        for line in text.splitlines(keepends=True):
            if cls._FENCE.match(line):
                fenced = not fenced
            if not fenced and (heading := cls._HEADING.match(line)):
                close()
                name, size = heading.group(1), 0
            size += len(line)
        close()
        return sections

    @classmethod
    def context_blocks(cls, blocks: list[str]) -> dict[str, int]:
        """Each ``<dynamic-context>`` block by id and heading, its envelope on its own."""
        sections: dict[str, int] = {}
        for block in blocks:
            match = cls._BLOCK.match(block)
            assert match, f"Unrecognized dynamic-context block: {block[:80]!r}"
            context_id, body = match.groups()
            sections.update(cls.headings(body, prefix=f"{context_id}/"))
            sections[f"{context_id}/(envelope)"] = len(block) - len(body)
        return sections

    @classmethod
    def code_tools(cls, reference: str) -> dict[str, int]:
        """The code-tools reference by tool: each ``/** … */ tools.x(…)`` block is one."""
        sections = {"(preamble)": 0}
        chunks = re.split(r"\n\n(?=/\*\* )", reference)
        for i, chunk in enumerate(chunks):
            size = len(chunk) + (2 if i < len(chunks) - 1 else 0)
            if match := cls._TOOL_BLOCK.match(chunk):
                sections[f"tools.{match.group(1)}"] = size
            else:
                sections["(preamble)"] += size
        return sections

    def over(
        self, budget: Measure | None, headroom: float, headroom_chars: int
    ) -> list[tuple[str, int, int | None]]:
        """``(name, chars, budget)`` for each part over its budget by more than its headroom.

        The headroom is ``headroom`` of the budget or ``headroom_chars``, whichever is larger.
        """

        def exceeds(chars: int, limit: int | None) -> bool:
            return limit is None or chars > max(limit * (1 + headroom), limit + headroom_chars)

        rows: list[tuple[str, int, int | None]] = []
        total = budget.total if budget else None
        if exceeds(self.total, total):
            rows.append(("TOTAL", self.total, total))
        for group, chars in self.groups.items():
            limit = budget.groups.get(group) if budget else None
            if exceeds(chars, limit):
                rows.append((f"{group} (group)", chars, limit))
            limits = budget.sections.get(group, {}) if budget else {}
            rows.extend(
                (f"{group}/{name}", size, limits.get(name))
                for name, size in self.sections[group].items()
                if exceeds(size, limits.get(name))
            )
        return rows


class BudgetFile(BaseModel):
    headroom: float
    headroom_chars: int
    scenarios: dict[str, Measure]

    @staticmethod
    def table(rows: list[tuple[str, int, int | None]]) -> str:
        width = max(len(name) for name, _, _ in rows)
        lines = [f"{'section':<{width}}  {'chars':>7}  {'budget':>7}  {'over':>7}  {'~tokens':>7}"]
        for name, chars, limit in rows:
            over = chars if limit is None else chars - limit
            lines.append(
                f"{name:<{width}}  {chars:>7,}  {'none' if limit is None else f'{limit:,}':>7}"
                f"  {over:>+7,}  {round(chars / CHARS_PER_TOKEN):>7,}"
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class BaselineRun:
    """A new, private dashboard thread with no repository, its first run on code mode."""

    admin: bool

    THREAD_ID: ClassVar[str] = "prompt-budget-thread"
    LOGIN: ClassVar[str] = "octocat"
    DASHBOARD_URL: ClassVar[str] = (
        "https://smith.example.com/o/00000000-0000-0000-0000-000000000000/robin"
    )
    WORKING_DIR: ClassVar[str] = "/workspace"

    @property
    def config(self) -> RunnableConfig:
        return {
            "configurable": {
                "__is_for_execution__": True,
                "thread_id": self.THREAD_ID,
                "github_login": self.LOGIN,
                "source": "dashboard",
                "admin_thread": self.admin,
            },
            "metadata": {"human_input": True},
        }

    async def catalog(self) -> Catalog:
        """The tool catalog the run starts with, as ``RunCatalog`` builds it for MDA."""
        config = self.config
        await index.create(self.THREAD_ID, runtime="mda", metadata={}, if_exists="do_nothing")
        SANDBOX_BACKENDS.pop(self.THREAD_ID, None)
        surface = ToolSurface()
        defaults = Settings(
            {
                "default_agent_model": TestModels.DEFAULT,
                "default_agent_reasoning_effort": TestModels.DEFAULT_EFFORT,
                "default_agent_subagent_model": TestModels.DEFAULT,
                "default_agent_subagent_reasoning_effort": "low",
            }
        )
        thread_settings = {"tool_mode": "code", "model_id": TestModels.DEFAULT}
        with (
            patch.dict(os.environ, {"CONFIGURED_ADMINS": self.LOGIN if self.admin else ""}),
            patch("openswe.server._mcp_tools_for", AsyncMock(return_value=MCPTools())),
            patch("openswe.server.resolve_github_token", AsyncMock(return_value=("ghp", None))),
            patch("openswe.server.resolve_triggering_user_identity", return_value=None),
            patch(
                "openswe.server.resolve_sandbox_work_dir",
                AsyncMock(return_value=self.WORKING_DIR),
            ),
            patch("openswe.server.cached_settings", AsyncMock(return_value=defaults)),
            patch("openswe.server.load_profile", AsyncMock(return_value=None)),
            patch("openswe.server.load_thread_settings", AsyncMock(return_value=thread_settings)),
        ):
            await AgentKind().catalog(config, surface)
            await surface.prepare()
        SANDBOX_BACKENDS.pop(self.THREAD_ID, None)
        run = RemoteRun(
            thread_id=self.THREAD_ID,
            assistant_id="agent",
            configurable=dict(config.get("configurable") or {}),
        )
        return RunCatalog(AgentKind(), run, surface, config).build()

    def system_prompt(self) -> str:
        rendered = construct_system_prompt(
            dashboard_base_url=self.DASHBOARD_URL,
            artifact_url=f"{self.DASHBOARD_URL}/agents/{self.THREAD_ID}/plan",
            admin=self.admin,
        ).state()["rendered_system_prompt"]
        assert isinstance(rendered, str)
        return rendered

    def context_blocks(self) -> list[str]:
        turn = TurnContext(working_dir=self.WORKING_DIR, source="dashboard")
        return [
            *(str(message["content"]) for message in turn.messages(())),
            TaskCoordinationMiddleware(self.THREAD_ID, None).instructions,
        ]

    @staticmethod
    def model_tool(spec: ToolSpec) -> StructuredTool:
        """A catalog tool as MDA offers it (``operation_tool`` in ``mda/rt/tools.py``)."""

        async def operate(**arguments: object) -> ToolMessage | Command:
            raise NotImplementedError

        return StructuredTool.from_function(
            coroutine=operate,
            name=spec.name,
            description=spec.description,
            args_schema=spec.parameters,
        )

    async def measure(self) -> Measure:
        catalog = await self.catalog()
        code_only = set(catalog.code_only)
        offered = [spec for spec in catalog.operations if spec.name not in catalog.excluded]
        reference = render_ptc_prompt(
            [self.model_tool(spec) for spec in offered if spec.name in code_only]
        )
        return Measure.of(
            {
                "system": Measure.headings(self.system_prompt()),
                "context": Measure.context_blocks(self.context_blocks()),
                "code_tools": Measure.code_tools(reference.strip()),
                "native_tools": {
                    spec.name: len(json.dumps(convert_to_openai_tool(self.model_tool(spec))))
                    for spec in offered
                    if spec.name not in code_only
                },
            }
        )


@pytest.fixture
def fixed_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment settings the prompt reads, the same wherever the test runs."""
    for name in (
        "OPENSWE_ENV",
        "LANGSMITH_LANGGRAPH_API_VARIANT",
        "DEFAULT_PROMPT_PATH",
        "OPENSWE_SOURCE_REPO",
        "OPENSWE_SOURCE_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "langchain-ai")
    monkeypatch.setattr("openswe.prompt.DEFAULT_PROMPT_PATH", None)

    async def private(thread_id: str) -> IndexedThread:
        return ThreadStoreOverClient.indexed(
            thread_id, {"metadata": {"visibility": "private", "owner_login": BaselineRun.LOGIN}}
        )

    monkeypatch.setattr(thread_reads, "THREADS", SimpleNamespace(get=private))


@pytest.mark.usefixtures("registry_db", "fixed_deployment")
async def test_prompt_sections_stay_within_budget() -> None:
    budget = BudgetFile.model_validate_json(BUDGET_PATH.read_text())
    measured = {
        "non_admin": await BaselineRun(admin=False).measure(),
        "admin": await BaselineRun(admin=True).measure(),
    }
    if os.environ.get(UPDATE_ENV):
        updated = BudgetFile(
            headroom=budget.headroom, headroom_chars=budget.headroom_chars, scenarios=measured
        )
        BUDGET_PATH.write_text(updated.model_dump_json(indent=2) + "\n")
        pytest.skip(f"Rewrote {BUDGET_PATH.name}; review and commit its diff")

    report = "\n\n".join(
        f"[{scenario}]\n{BudgetFile.table(rows)}"
        for scenario, measure in measured.items()
        if (
            rows := measure.over(
                budget.scenarios.get(scenario), budget.headroom, budget.headroom_chars
            )
        )
    )
    assert not report, (
        f"Prompt sections over budget in {BUDGET_PATH.name} by more than its "
        f"headroom, {budget.headroom:.0%} or {budget.headroom_chars} chars, whichever is larger "
        f"('none': no budget yet; ~{CHARS_PER_TOKEN} chars per token).\n\n{report}\n\nTrim what grew, or accept it: run `make prompt-budget` "
        "and commit the budget file's diff."
    )
