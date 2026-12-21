import gc
from typing import Annotated
from unittest.mock import patch

import pytest
from langchain_core.tools import BaseTool, StructuredTool, tool
from langgraph.prebuilt import InjectedState
from mcp.types import Tool
from pydantic import ValidationError
from runtime_api.catalog import ToolSpec
from runtime_api.tool_messages import MessageView

from openswe.agent_api import operations, run_catalog
from openswe.agent_api.operations import Injections
from openswe.agent_api.run_catalog import RunCatalog
from openswe.agent_api.tool_set_build import ToolSetBuild
from openswe.agent_api.tool_sets import ToolSet
from openswe.mcp.models import MCPToolProvenance
from openswe.mcp.runtime import ListedTools, MCPTools, _wrap_tool
from openswe.prompts import apply_tool_descriptions
from openswe.reviewer import reviewer_tools
from openswe.sandboxes import tool_runtime
from openswe.sandboxes.tool_models import ToolDescription
from openswe.sandboxes.tool_runtime import ToolSurface, tool_parameters
from openswe.tools import get_thread, list_threads, slack_reply


def test_backend_tools_request_only_the_state_they_use_without_exposing_it_to_the_model() -> None:
    offered = [*reviewer_tools(), *apply_tool_descriptions([get_thread, list_threads, slack_reply])]
    specs = RunCatalog.specs_for(
        {t.name: t for t in offered},
        [
            ToolDescription(name=t.name, description=t.description, parameters=tool_parameters(t))
            for t in offered
        ],
        {},
        from_code=True,
    )
    by_name = {spec.name: spec for spec in specs}
    for name in ("get_thread", "list_threads", "slack_reply", "add_finding", "publish_review"):
        spec = by_name[name]
        properties = spec.parameters["properties"]
        assert isinstance(properties, dict) and "state" not in properties
        assert not spec.reads_all
    for name in ("get_thread", "list_threads"):
        assert by_name[name].message_view == MessageView.SENDER
        assert "messages" in by_name[name].reads
    assert by_name["slack_reply"].message_view == MessageView.SLACK_REPLY
    assert set(by_name["slack_reply"].reads) == {"messages", "selected_model_id", "selected_effort"}
    for name in ("add_finding", "publish_review"):
        assert "messages" not in by_name[name].reads
        # The backend rebuilds the diff index from its text.
        assert "diff_text" in by_name[name].reads
    assert {
        "review_approval_errors",
        "review_approval_policy",
        "review_config_errors",
        "review_skills_unavailable",
        "review_earlier_finding_ids",
    } <= set(by_name["publish_review"].reads)


def _reads_route(route: Annotated[str | None, InjectedState("model_route")], text: str) -> str:
    """Read the route."""
    return f"{route}:{text}"


def test_a_tools_signature_is_read_once_however_often_its_injections_are_asked() -> None:
    """Every run's start asks for every tool's; reading the signature each time held the loop."""

    def reads_route(route: Annotated[str | None, InjectedState("model_route")], text: str) -> str:
        """Read the route."""
        return f"{route}:{text}"

    first, again = (tool(reads_route), tool(reads_route))

    with patch.object(operations, "get_type_hints", wraps=operations.get_type_hints) as read:
        injections = [Injections.of(first), Injections.of(again), Injections.of(first)]

    read.assert_called_once()
    assert all(found.reads == ["model_route"] and not found.reads_all for found in injections)


def test_a_functions_injections_are_dropped_with_it() -> None:
    """An integration's tools are built per run, so their entries must not outlive them."""

    def per_run(state: Annotated[dict, InjectedState()]) -> str:
        """A tool built for one run."""
        return str(state)

    built = StructuredTool.from_function(per_run)
    assert Injections.of(built).reads_all
    assert per_run in operations._INJECTIONS  # noqa: SLF001

    del built, per_run
    gc.collect()

    assert not any(
        getattr(function, "__name__", "") == "per_run"
        for function in operations._INJECTIONS  # noqa: SLF001
    )


def test_a_function_that_cannot_be_weakly_referenced_is_read_each_time() -> None:
    class Unreferenceable:
        __slots__ = ()

        def __call__(self, text: str) -> str:
            return text

    built = tool(_reads_route)
    object.__setattr__(built, "func", Unreferenceable())

    assert Injections.of(built) == Injections({})


def _listed(
    login: str, *, description: str = "Search the tracker.", limit: int | bool = 50
) -> BaseTool:
    """A person's MCP tool as one run start lists it: every start builds it anew."""
    return _wrap_tool(
        "tracker",
        "https://tracker.example/mcp",
        "streamable_http",
        Tool(
            name="search",
            description=description,
            input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer", "maximum": limit}},
            },
        ),
        ListedTools(),
        ("managed_tools", login),
        (),
        MCPToolProvenance(connection_name="tracker", scope="managed", overridden_scopes=[]),
    )


def _spec(listed: BaseTool, build: ToolSetBuild | None = None) -> ToolSpec:
    by_name = {listed.name: listed}
    (spec,) = RunCatalog.specs_for(
        by_name, ToolSurface.describe(by_name), {}, from_code=True, build=build
    )
    return spec


def test_a_start_reuses_the_spec_of_an_integration_it_lists_again() -> None:
    """Each start lists a person's integrations as new tools; building every spec again
    held the event loop, and the new specs missed the digest kept for the same set."""
    # Both listings live at once, as the one a replica keeps for tool calls outlives a start.
    listed, listed_again = _listed("ada"), _listed("ada")
    first = _spec(listed)
    again_build = ToolSetBuild()
    again = _spec(listed_again, again_build)

    assert again is first
    assert again_build.counts["spec_cache_misses"] == 0
    # Nothing of the tool but what the spec is kept by feeds it: it reads no run state.
    assert Injections.of(listed_again) == Injections({})
    assert not first.reads and not first.reads_all and first.message_view is None


def test_a_kept_spec_is_not_reused_for_another_person_or_a_changed_tool() -> None:
    ada = _spec(_listed("ada"))

    theirs = _listed("grace")
    grace = _spec(theirs)
    assert grace.mcp_target == MCPTools.target(theirs) != ada.mcp_target

    narrowed = _spec(_listed("ada", limit=10))
    assert narrowed.parameters["properties"] == {"limit": {"type": "integer", "maximum": 10}}
    # ``1`` and ``True`` are equal to Python, and different schemas to the model.
    one, true = _spec(_listed("ada", limit=1)), _spec(_listed("ada", limit=True))
    assert '"maximum":1}' in one.model_dump_json()
    assert '"maximum":true}' in true.model_dump_json()
    reworded = _spec(_listed("ada", description="Search every project."))
    assert reworded.description.startswith("Search every project.")
    assert narrowed.mcp_target == reworded.mcp_target == ada.mcp_target


def _described(listed: BaseTool) -> ToolDescription:
    (described,) = ToolSurface.describe({listed.name: listed})
    return described


def test_a_start_reuses_the_description_of_an_integration_it_lists_again() -> None:
    """Each start lists a person's integrations as new tools; describing every one again
    checked every value of its schema, which held the event loop."""
    listed, listed_again = _listed("ada"), _listed("ada")
    first = _described(listed)
    again = _described(listed_again)

    assert again is first
    # Nothing in a description says whose tool it is, so another person's is the same one,
    # while the spec built from it still calls that person's own connection.
    theirs = _listed("grace")
    assert _described(theirs) is first
    assert _spec(theirs).mcp_target != _spec(listed).mcp_target


def test_a_reused_description_is_the_one_a_start_would_build() -> None:
    def start() -> tuple[ToolDescription, str]:
        listed = _listed("ada")
        return _described(listed), ToolSet([_spec(listed)]).digest

    reused, reused_digest = start()[0], start()[1]
    tool_runtime._DESCRIBED.clear()
    run_catalog._SPEC_CACHE.clear()
    built, built_digest = start()

    assert built is not reused
    assert built.model_dump_json() == reused.model_dump_json()
    assert built_digest == reused_digest
    assert reused.parameters["properties"] == {"limit": {"type": "integer", "maximum": 50}}
    assert reused.mcp_provenance == MCPToolProvenance(
        connection_name="tracker", scope="managed", overridden_scopes=[]
    )


def test_a_kept_description_is_not_reused_for_a_changed_tool() -> None:
    ada = _described(_listed("ada"))

    narrowed = _described(_listed("ada", limit=10))
    assert narrowed.parameters["properties"] == {"limit": {"type": "integer", "maximum": 10}}
    # ``1`` and ``True`` are equal to Python, and different schemas to the model.
    one, true = _described(_listed("ada", limit=1)), _described(_listed("ada", limit=True))
    assert '"maximum":1}' in one.model_dump_json()
    assert '"maximum":true}' in true.model_dump_json()
    reworded = _described(_listed("ada", description="Search every project."))
    assert reworded.description.startswith("Search every project.")
    # The same tool from a connection that overrides another says so, to the model too.
    overriding = _listed("ada")
    overriding.metadata = {
        **(overriding.metadata or {}),
        "mcp_provenance": MCPToolProvenance(
            connection_name="tracker", scope="managed", overridden_scopes=["managed"]
        ),
    }
    relisted = _described(overriding)
    assert relisted.mcp_provenance is not None
    assert relisted.mcp_provenance.overridden_scopes == ["managed"]
    assert relisted.description != ada.description
    assert ada.parameters["properties"] == {"limit": {"type": "integer", "maximum": 50}}


def test_kept_descriptions_are_bounded_and_drop_the_least_recently_used() -> None:
    tool_runtime._DESCRIBED.clear()
    with patch.object(tool_runtime, "_DESCRIBED_LIMIT", 2):
        first = _described(_listed("ada", limit=1))
        second = _described(_listed("ada", limit=2))
        assert _described(_listed("ada", limit=1)) is first
        _described(_listed("ada", limit=3))

        assert len(tool_runtime._DESCRIBED) == 2
        assert _described(_listed("ada", limit=1)) is first
        assert _described(_listed("ada", limit=2)) is not second


def test_a_schema_that_is_not_json_is_still_refused() -> None:
    listed = _listed("ada")
    with (
        patch.object(tool_runtime, "tool_parameters", return_value={"default": object()}),
        pytest.raises(ValidationError),
    ):
        _described(listed)
    kept = len(tool_runtime._DESCRIBED)
    with (
        patch.object(tool_runtime, "tool_parameters", return_value={"default": {1, 2}}),
        pytest.raises(ValidationError),
    ):
        _described(listed)
    assert len(tool_runtime._DESCRIBED) == kept
