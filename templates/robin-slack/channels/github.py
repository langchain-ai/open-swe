"""GitHub, through the deployment's own GitHub App: its token is what the sandbox reaches
GitHub with (``standalone.sandbox``). `mda deploy` sets the App up only for a channel that
handles an event, so it takes one and starts nothing from it."""

from managed_deepagents import GitHubChannelThread, GitHubEvent, GitHubIssuePayload, channels


def start_nothing(event: GitHubEvent[GitHubIssuePayload], thread: GitHubChannelThread) -> None:
    """Robin answers in Slack only."""
    return


channel = channels.github(
    app={"permissions": {"contents": "write", "pull_requests": "write", "issues": "write"}},
    on_event={"issues.opened": start_nothing},
    transport="channel_service",
)
