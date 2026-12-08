from unittest.mock import AsyncMock, patch

import pytest
from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT

from openswe import reviewer
from openswe.dashboard.settings import Settings
from openswe.review_scout import graph as scout
from openswe.sandboxes.tool_runtime import ToolSurface
from openswe.search_policy import SHELL_SEARCH_EXCLUDED_TOOLS
from tests.agent.test_agent_assembly_context import _agent_catalog, _base_config
from tests.agent.test_agent_assembly_context import saved_thread_scope as saved_thread_scope

pytestmark = pytest.mark.usefixtures("registry_db")


_PLANNERS = ["main", "reviewer", "review-scout"]


async def _planned(kind: str) -> ToolSurface:
    if kind == "main":
        planned = (await _agent_catalog())["surface"]
        assert isinstance(planned, ToolSurface)
        return planned
    module = reviewer if kind == "reviewer" else scout
    plan = reviewer.reviewer_catalog if kind == "reviewer" else scout.review_scout_catalog
    surface = ToolSurface()
    with patch.object(module, "cached_settings", AsyncMock(return_value=Settings({}))):
        await plan(_base_config(), surface)
    return surface


async def test_the_agent_applies_the_shared_search_policy(
    saved_thread_scope: dict[str, object],
) -> None:
    # The reviewer's and the scout's are MDA's, the same for each of their runs (``rt/kinds.py``).
    surface = await _planned("main")
    assert set(surface.loop.hidden_tools) >= SHELL_SEARCH_EXCLUDED_TOOLS


async def test_the_scouts_subagent_only_reads(saved_thread_scope: dict[str, object]) -> None:
    # With the scout's own tools, a subagent could place hunks and overwrite the
    # people's-input summary with its brief.
    surface = await _planned("review-scout")

    (subagent,) = surface.subagents
    assert subagent.tools is not None
    assert not {
        "record_human_input",
        "walkthrough_plan_chunk",
        "walkthrough_split_hunks",
        "walkthrough_move_to_other",
    } & set(subagent.tools)
    assert subagent.description != GENERAL_PURPOSE_SUBAGENT["description"]
    assert subagent.system_prompt != GENERAL_PURPOSE_SUBAGENT["system_prompt"]


@pytest.mark.parametrize("kind", _PLANNERS)
async def test_a_planned_run_leaves_the_file_and_shell_tools_to_mda(
    kind: str, saved_thread_scope: dict[str, object]
) -> None:
    surface = await _planned(kind)

    await surface.prepare()

    # The file and shell tools are MDA's own.
    assert not {"ls", "read_file", "write_file", "edit_file", "execute"} & surface.tools.keys()
    assert {
        getattr(tool, "name", getattr(tool, "__name__", "")) for tool in surface.base_tools
    } <= (surface.tools.keys() | SHELL_SEARCH_EXCLUDED_TOOLS)
