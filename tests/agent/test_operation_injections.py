import gc
from typing import Annotated
from unittest.mock import patch

from langchain_core.tools import BaseTool, StructuredTool, tool
from langgraph.prebuilt import InjectedState
from mcp.types import Tool
from runtime_api.catalog import ToolSpec
from runtime_api.tool_messages import MessageView

from openswe.agent_api import operations
from openswe.agent_api.operations import Injections
from openswe.agent_api.run_catalog import RunCatalog
from openswe.agent_api.tool_set_build import ToolSetBuild
from openswe.mcp.models import MCPToolProvenance
from openswe.mcp.runtime import MCPTools, _wrap_tool
from openswe.prompts import apply_tool_descriptions
from openswe.reviewer import reviewer_tools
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
