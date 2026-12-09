import pytest

from openswe.middleware.require_user_reply import SLACK_REPLY_SURFACE
from openswe.prompt import TurnContext
from openswe.run_config import RunConfig
from openswe.server import _initial_reply_surface

GUIDE = "### Slack Replies"


@pytest.mark.parametrize(
    "turn",
    [
        TurnContext(working_dir="/work", source="slack", slack_context=True),
        TurnContext(working_dir="/work", source="slack", slack_context=True, slack_ask=True),
        TurnContext(
            working_dir="/work",
            source="slack",
            slack_context=True,
            slack_ask=True,
            slack_by_the_way=True,
        ),
        TurnContext(working_dir="/work", source="schedule", automation_slack_reply=True),
        # A background completion or channel kickoff that still answers in Slack.
        TurnContext(
            working_dir="/work",
            source="background_task",
            slack_context=True,
            slack_reply_route=True,
        ),
        TurnContext(
            working_dir="/work",
            source="incidents_agent",
            slack_context=True,
            slack_reply_route=True,
        ),
    ],
)
def test_slack_routed_runs_get_reply_guide(turn: TurnContext) -> None:
    assert GUIDE in turn.source_guidance()


@pytest.mark.parametrize(
    "turn",
    [
        TurnContext(working_dir="/work"),
        TurnContext(working_dir="/work", source="schedule"),
        TurnContext(working_dir="/work", source="github"),
        TurnContext(working_dir="/work", source="linear"),
        # A web follow-up keeps its Slack thread reference but answers on the web.
        TurnContext(working_dir="/work", source="dashboard", slack_context=True),
        TurnContext(working_dir="/work", source="background_task", slack_context=True),
    ],
)
def test_other_runs_omit_reply_guide(turn: TurnContext) -> None:
    assert GUIDE not in turn.source_guidance()


@pytest.mark.parametrize(
    ("config", "slack"),
    [
        ({"source": "slack", "background_task_completion": True}, True),
        ({"source": "incidents_agent"}, True),
        ({"source": "dashboard", "background_task_completion": True}, False),
        ({"source": "github"}, False),
    ],
)
def test_reply_route_follows_the_thread_not_the_source_template(
    config: dict[str, object], slack: bool
) -> None:
    cfg = RunConfig.parse(
        {"thread_id": "t", "slack_thread": {"channel_id": "C1", "thread_ts": "1.2"}, **config}
    )
    assert (_initial_reply_surface(cfg) == SLACK_REPLY_SURFACE) is slack
