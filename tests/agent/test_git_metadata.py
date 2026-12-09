from langchain_core.runnables import RunnableConfig

from openswe.agent_api.git_metadata import trace_actor

_CONFIG: RunnableConfig = {
    "configurable": {"repo": {"owner": "acme", "name": "widgets"}},
    "metadata": {"ls_attribution_identifier": "alice"},
}


def test_an_agent_turn_names_no_repo_from_where_its_thread_was_routed() -> None:
    assert trace_actor(_CONFIG, reviews=False) == {
        "ls_repo_provider": "github",
        "ls_attribution_identifier": "alice",
    }


def test_a_review_names_its_pull_requests_repo() -> None:
    assert trace_actor(_CONFIG, reviews=True)["ls_git_repo"] == "acme/widgets"
