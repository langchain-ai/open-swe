"""Per-PR spend cap on automatic push-triggered re-reviews."""

import math
from collections.abc import Mapping
from typing import Final, Self

from pydantic import BaseModel

from openswe.agent_cost import RUN_COST_KEY_PREFIX, read_run_cost
from openswe.dashboard.settings import DEFAULT_AUTO_REVIEW_SPEND_LIMIT_USD
from openswe.github.checks import complete_review_check_run, create_review_check_run
from openswe.review.findings import set_reviewer_thread_metadata
from openswe.review.publish import delete_status_comment, post_status_comment, status_comment_marker
from openswe.utils.dashboard_links import dashboard_review_url

_MAX_PENDING_INVOCATION_IDS: Final = 200


class AutoReviewSpendCap(BaseModel):
    """Per-PR automatic push re-review spend allowance tracked on reviewer thread metadata."""

    invocation_ids: tuple[str, ...] = ()
    settled_spend_usd: float = 0.0
    allowance_spend_usd: float = 0.0
    paused: bool = False
    paused_comment_id: int | None = None
    paused_check_run_id: int | None = None
    limit_usd: float = DEFAULT_AUTO_REVIEW_SPEND_LIMIT_USD

    @staticmethod
    def _valid_usd(value: object) -> float | None:
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        ):
            return float(value)
        return None

    @classmethod
    def _split_invocations(
        cls, metadata: Mapping[str, object], invocation_ids: tuple[str, ...]
    ) -> tuple[float, list[str]]:
        """Return ``(priced_total_usd, unpriced_invocation_ids)`` for ``invocation_ids``."""
        priced = 0.0
        unpriced: list[str] = []
        for invocation_id in dict.fromkeys(invocation_ids):
            cost = cls._valid_usd(
                read_run_cost(metadata.get(f"{RUN_COST_KEY_PREFIX}{invocation_id}"))
            )
            if cost is not None:
                priced += cost
            else:
                unpriced.append(invocation_id)
        return priced, unpriced

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, object], *, limit_usd: float) -> Self:
        raw_ids = metadata.get("auto_review_invocation_ids")
        invocation_ids = (
            tuple(item for item in raw_ids if isinstance(item, str) and item)
            if isinstance(raw_ids, list)
            else ()
        )
        settled = cls._valid_usd(metadata.get("auto_review_settled_spend_usd")) or 0.0
        priced, _ = cls._split_invocations(metadata, invocation_ids)
        raw_comment_id = metadata.get("paused_comment_id")
        raw_check_id = metadata.get("paused_check_run_id")
        return cls(
            invocation_ids=invocation_ids,
            settled_spend_usd=settled,
            allowance_spend_usd=settled + priced,
            paused=metadata.get("auto_review_paused") is True,
            paused_comment_id=raw_comment_id if type(raw_comment_id) is int else None,
            paused_check_run_id=raw_check_id if type(raw_check_id) is int else None,
            limit_usd=max(float(limit_usd), 0.0),
        )

    @property
    def reached(self) -> bool:
        return self.limit_usd > 0 and self.allowance_spend_usd >= self.limit_usd

    def track_metadata(
        self, metadata: Mapping[str, object], invocation_id: str
    ) -> dict[str, object]:
        """Fold finalized spend into ``auto_review_settled_spend_usd`` and track ``invocation_id``."""
        priced, unpriced = self._split_invocations(metadata, self.invocation_ids)
        pending = [*unpriced, invocation_id][-_MAX_PENDING_INVOCATION_IDS:]
        return {
            "auto_review_settled_spend_usd": self.settled_spend_usd + priced,
            "auto_review_invocation_ids": pending,
            "auto_review_paused": False,
        }

    @staticmethod
    def reset_metadata() -> dict[str, object]:
        """Start a fresh automatic push re-review allowance."""
        return {
            "auto_review_settled_spend_usd": 0.0,
            "auto_review_invocation_ids": [],
            "auto_review_paused": False,
            "paused_comment_id": None,
            "paused_check_run_id": None,
        }

    @staticmethod
    async def clear_paused_artifacts(
        metadata: Mapping[str, object] | None,
        *,
        owner: str,
        repo: str,
        token: str,
    ) -> None:
        """Remove the paused-notice comment and neutralize any paused check run."""
        if not metadata:
            return
        comment_id = metadata.get("paused_comment_id")
        if type(comment_id) is int:
            await delete_status_comment(owner=owner, repo=repo, comment_id=comment_id, token=token)
        check_run_id = metadata.get("paused_check_run_id")
        if type(check_run_id) is int:
            await complete_review_check_run(
                owner=owner,
                repo=repo,
                check_run_id=check_run_id,
                token=token,
                conclusion="neutral",
                title="Superseded by a newer review",
                summary="Automatic reviews were resumed on this pull request.",
            )

    @staticmethod
    def format_usd(amount: float) -> str:
        rounded = round(amount, 2)
        if rounded.is_integer():
            return f"${int(rounded)}"
        return f"${rounded:.2f}"

    def paused_comment_body(self, *, owner: str, repo: str, pr_number: int) -> str:
        review_url = dashboard_review_url(owner, repo, pr_number)
        spent = self.format_usd(self.allowance_spend_usd)
        limit = self.format_usd(self.limit_usd)
        resume = (
            f"[Resume reviews in Robin]({review_url}) or ask Robin to review this PR"
            if review_url
            else "Resume reviews in Robin or ask Robin to review this PR"
        )
        return (
            "## ⏸️ Robin Review: automatic reviews paused\n\n"
            f"Robin paused automatic reviews on this pull request after spending {spent} "
            f"(limit: {limit}). {resume} to re-enable automatic reviews with another {limit} "
            f"allowance.\n\n"
            f"{status_comment_marker(pr_number)}"
        )

    async def pause(
        self,
        *,
        thread_id: str,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        token: str,
    ) -> None:
        """Pause automatic push re-reviews and notify the pull request once."""
        await set_reviewer_thread_metadata(
            thread_id,
            watch=False,
            head_sha=head_sha,
            extra={"auto_review_paused": True},
        )
        review_url = dashboard_review_url(owner, repo, pr_number)
        spent = self.format_usd(self.allowance_spend_usd)
        limit = self.format_usd(self.limit_usd)
        resume_hint = (
            f"Resume reviews in Robin ({review_url}) to re-enable them."
            if review_url
            else "Resume reviews in Robin to re-enable them."
        )
        check_run_id = await create_review_check_run(
            owner=owner,
            repo=repo,
            head_sha=head_sha,
            token=token,
            details_url=review_url,
            conclusion="action_required",
            title="Automatic reviews paused",
            summary=(
                f"Robin paused automatic reviews after spending {spent} (limit: {limit}). "
                f"{resume_hint}"
            ),
        )
        if self.paused_comment_id is not None:
            await delete_status_comment(
                owner=owner, repo=repo, comment_id=self.paused_comment_id, token=token
            )
        new_comment_id = await post_status_comment(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            body=self.paused_comment_body(owner=owner, repo=repo, pr_number=pr_number),
            token=token,
        )
        updates: dict[str, object] = {}
        if check_run_id is not None:
            updates["paused_check_run_id"] = check_run_id
        if new_comment_id is not None:
            updates["paused_comment_id"] = new_comment_id
        if updates:
            await set_reviewer_thread_metadata(thread_id, extra=updates)
