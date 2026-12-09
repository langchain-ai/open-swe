"""What a turn's trace says of its git work that only the backend knows.

Who the turn acts for goes in the run's catalog. The pull requests a run's
operations open or find go back with each operation's result; the runtime
fingerprints the thread's checkouts itself and reconciles both into the trace.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from langchain_core.runnables import RunnableConfig
from pydantic import JsonValue
from runtime_api.operations import PullRequestHead

from openswe.run_config import RunConfig
from openswe.trace_metadata import BILLING_FIELDS

_pull_requests: ContextVar[list[PullRequestHead] | None] = ContextVar(
    "git_trace_pr_targets", default=None
)


def trace_actor(config: RunnableConfig, *, reviews: bool) -> dict[str, JsonValue]:
    """Who the turn's git work is credited to, plus, for a run that ``reviews`` a pull
    request, that pull request's repo until the turn's own work names one.

    Any other run's repo is only where the thread was routed, which says nothing of what
    the turn worked on, so its trace names a repo only once the turn's git work, or the
    thread's latest turn with git work, does."""
    metadata: dict[str, JsonValue] = {"ls_repo_provider": "github"}
    if reviews and (repo := RunConfig.from_config(config).repo_full_name):
        metadata["ls_git_repo"] = repo
    for key in BILLING_FIELDS:
        value = config.get("metadata", {}).get(key)
        if isinstance(value, str) and value:
            metadata[key] = value
    attribution = config.get("metadata", {}).get("ls_attribution_identifier")
    if isinstance(attribution, str) and attribution:
        metadata["ls_attribution_identifier"] = attribution
    return metadata


@contextmanager
def collect_pr_targets() -> Iterator[list[PullRequestHead]]:
    """The pull requests the block's operation records with ``record_pr_target``."""
    heads: list[PullRequestHead] = []
    token = _pull_requests.set(heads)
    try:
        yield heads
    finally:
        _pull_requests.reset(token)


def record_pr_target(repo: str, branch: str) -> None:
    heads = _pull_requests.get()
    if heads is not None and repo and branch:
        heads.append(PullRequestHead(repo=repo, branch=branch))
