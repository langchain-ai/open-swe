import gc
from typing import Annotated
from unittest.mock import patch

from langchain_core.tools import StructuredTool, tool
from langgraph.prebuilt import InjectedState
from runtime_api.tool_messages import MessageView

from openswe.agent_api import operations
from openswe.agent_api.operations import Injections
from openswe.agent_api.run_catalog import RunCatalog
from openswe.prompts import apply_tool_descriptions
from openswe.reviewer import reviewer_tools
from openswe.sandboxes.tool_models import ToolDescription
from openswe.sandboxes.tool_runtime import tool_parameters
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
