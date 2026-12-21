"""Human review requests: a Slack card asking people to review one pull request.

A request has a kind. An ``expedited`` request is a vote on what its card showed of
a tiny pull request: it pins the head SHA the card was posted for and a fingerprint
of the diff it drew, and one approval from someone other than the author completes
it. A ``standard`` request is a card in the repository's review channel that people
sign up to review on GitHub; it merges once they approve. A ``posted`` request is
someone's own message linking the pull request in its review channel: Open SWE never
edits it, only reacts to it when the pull request is approved or merged, and never
merges.

One request per pull request may be ``open`` at a time, whatever its kind; a partial
unique index enforces that. A participant is a ``users.id``, never a GitHub or Slack
handle.
"""

import re
from collections import Counter
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal, Self, TypedDict
from uuid import UUID, uuid7

from markdown_it import MarkdownIt
from pydantic import JsonValue
from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Text,
    cast,
    desc,
    func,
    inspect,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship, selectinload

from openswe.config import ENV
from openswe.database import postgres
from openswe.database.orm import NOW, Base
from openswe.expedited_review.eligibility import ExcludedHunk
from openswe.github.org_membership import OPEN_SWE_AUTHOR_LOGINS
from openswe.github.pull_request_key import PullRequestKey
from openswe.github.pull_requests import PullRequest
from openswe.github.repositories import Repository
from openswe.human_review.pick_message import PickMessage
from openswe.run_config import RunConfig
from openswe.slack.channels import SlackChannel
from openswe.slack.client import get_slack_permalink
from openswe.slack.dm import DmOrigin
from openswe.slack.records import lookup_slack_thread_id
from openswe.ui_invalidations import Topic
from openswe.users import User
from openswe.utils.json_types import JsonObject
from openswe.webhooks.event_log import EventLog, EventRefs


class PostedReviewChangedError(Exception):
    """The watched Slack post stopped being the active request before replacement."""


RequestKind = Literal["expedited", "standard", "posted"]
RequestState = Literal["open", "merged", "rejected", "superseded", "cancelled"]
# ``approve`` and ``reject`` are Slack votes on an expedited card; ``review`` is a
# person signed up to review a standard request on GitHub; ``picked`` is someone
# Open SWE asked who has not accepted yet, so the request is still open to anyone;
# ``expired`` is a pick that was not accepted in time, kept so it is not picked again.
ParticipantDecision = Literal["approve", "reject", "review", "picked", "expired"]
SUPPLEMENTARY_REVIEWS_KEY = "supplementary_reviews"
AUTO_ASSIGN_ASKED = "auto_assign_asked"

_PR_MARKDOWN = MarkdownIt("commonmark", {"html": True})
_LINEAR_ISSUE_URL = re.compile(
    r"(?<![\w/:@.?=&%#-])https://linear\.app/"
    r"(?:(?P<workspace>[a-zA-Z0-9-]{1,80})/)?issue/"
    r"(?P<issue>[A-Z][A-Z0-9]{0,31}-[0-9]{1,16})"
    r"(?:/[a-zA-Z0-9_-]+)?/?(?:[?#][^\s<>]*)?"
    r"(?=$|[\s),;!\]>]|[.:](?=$|[\s)\]>]))"
)


class ChannelChoice(TypedDict):
    id: str
    name: str


def slack_mention(user: User | None, fallback_login: str) -> str:
    """A Slack mention for ``user``, or their GitHub handle when Slack is not linked."""
    if user is not None and user.slack_user_id:
        return f"<@{user.slack_user_id}>"
    return f"@{fallback_login}"


class HumanReviewParticipant(Base):
    __tablename__ = "human_review_participant"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    request_id: Mapped[UUID] = mapped_column(
        ForeignKey("human_review_request.id", ondelete="CASCADE"), primary_key=True, init=False
    )
    decision: Mapped[ParticipantDecision] = mapped_column(Text, default="approve")
    github_review_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    github_review_sha: Mapped[str] = mapped_column(server_default="", default="")
    assigned_by_agent: Mapped[bool] = mapped_column(server_default="false", default=False)
    joined_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    dm_channel_id: Mapped[str] = mapped_column(server_default="", default="")
    dm_ts: Mapped[str] = mapped_column(server_default="", default="")
    dm_text: Mapped[str] = mapped_column(server_default="", default="")
    user: Mapped[User] = relationship(init=False)

    @property
    def pick_message(self) -> PickMessage | None:
        """The DM that asked them to take the pick; ``None`` when it was never recorded."""
        if not self.dm_channel_id or not self.dm_ts:
            return None
        return PickMessage(channel_id=self.dm_channel_id, ts=self.dm_ts, text=self.dm_text)

    @property
    def github_login(self) -> str:
        return self.user.login_for("github")

    @property
    def slack_mention(self) -> str:
        return slack_mention(self.user, self.github_login)


class HumanReviewRequest(Base):
    __tablename__ = "human_review_request"

    pull_request_id: Mapped[UUID] = mapped_column(ForeignKey("pull_request.id", ondelete="CASCADE"))
    head_sha: Mapped[str]
    kind: Mapped[RequestKind] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(primary_key=True, default_factory=uuid7)
    thread_id: Mapped[str] = mapped_column(server_default="", default="")
    requested_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    diff_fingerprint: Mapped[str] = mapped_column(server_default="", default="")
    # Hunks the agent left off an expedited card as qualifying under the target repo's auto-approve rules.
    excluded_hunks: Mapped[list[ExcludedHunk]] = mapped_column(JSONB, default_factory=list)
    tldr: Mapped[str] = mapped_column(server_default="", default="")
    state: Mapped[RequestState] = mapped_column(Text, default="open")
    detail: Mapped[str] = mapped_column(server_default="", default="")
    slack_channel_id: Mapped[str] = mapped_column(server_default="", default="")
    # Empty for a standard card posted at the top of the review channel.
    slack_thread_ts: Mapped[str] = mapped_column(server_default="", default="")
    slack_dm_channel_id: Mapped[str] = mapped_column(server_default="", default="")
    slack_dm_message_ts: Mapped[str] = mapped_column(server_default="", default="")
    slack_message_ts: Mapped[str] = mapped_column(server_default="", default="")
    # Slack only renders a file cited when the message is first posted, so updates reuse it.
    slack_diff_file_id: Mapped[str] = mapped_column(server_default="", default="")
    auto_merge: Mapped[bool] = mapped_column(server_default="true", default=True)
    # A draft PR's expedited card offers only "Mark ready", to its author, until they click it.
    awaiting_ready: Mapped[bool] = mapped_column(server_default="false", default=False)
    # The posted card is a thread reply also sent to the channel.
    slack_broadcast: Mapped[bool] = mapped_column(server_default="false", default=False)
    # Channels the card offers to be sent to, its own first; fixed when it is posted.
    slack_channel_choices: Mapped[list[ChannelChoice]] = mapped_column(JSONB, default_factory=list)
    # A top-level copy in another channel. The channel stays after the copy is deleted,
    # so the author's later cards offer it again.
    slack_copy_channel_id: Mapped[str] = mapped_column(server_default="", default="")
    slack_copy_ts: Mapped[str] = mapped_column(server_default="", default="")
    run_config: Mapped[JsonObject] = mapped_column(JSONB, default_factory=dict)
    # A posted request's approved reaction went on at this time.
    approved_at: Mapped[datetime | None] = mapped_column(default=None)
    # When a posted request's pull request last turned green; ``None`` while it is not.
    ready_since: Mapped[datetime | None] = mapped_column(default=None)
    participants: Mapped[list[HumanReviewParticipant]] = relationship(
        default_factory=list,
        cascade="all, delete-orphan",
        order_by=lambda: HumanReviewParticipant.joined_at,
    )
    created_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    updated_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    pull_request: Mapped[PullRequest] = relationship(init=False)
    requested_by: Mapped[User | None] = relationship(
        init=False, foreign_keys=[requested_by_user_id]
    )

    @property
    def active(self) -> bool:
        return self.state == "open"

    @property
    def unpublished(self) -> bool:
        """An open expedited request, ready for approval, whose card is not posted yet."""
        return (
            self.kind == "expedited"
            and self.state == "open"
            and not self.awaiting_ready
            and not self.slack_message_ts
        )

    @property
    def pending_diff_file_id(self) -> str:
        """The diff image uploaded for this card that Slack had not processed when it was drawn."""
        image = self.run_config.get("slack_diff_image")
        if isinstance(image, list) and len(image) == 3 and isinstance(image[2], str):
            return image[2] if image[2] != self.slack_diff_file_id else ""
        return ""

    @property
    def has_card(self) -> bool:
        """Whether the Slack message is Open SWE's card rather than someone's own post."""
        return self.kind != "posted"

    @property
    def approvals(self) -> list[HumanReviewParticipant]:
        """Slack approvals from anyone but the author; older cards may still hold an author's vote."""
        return [
            participant
            for participant in self.participants
            if participant.decision == "approve"
            and not self.is_author(participant.user_id, participant.github_login)
        ]

    @property
    def approved(self) -> bool:
        """One approval from someone other than the author is enough."""
        return bool(self.approvals)

    @property
    def reviewers(self) -> list[HumanReviewParticipant]:
        """People signed up to review a standard request, in the order they joined."""
        return [p for p in self.participants if p.decision == "review"]

    @property
    def picks(self) -> list[HumanReviewParticipant]:
        """People Open SWE asked to review who have not accepted yet."""
        return [p for p in self.participants if p.decision == "picked"]

    def snoozed_until(self, user_id: UUID) -> datetime | None:
        value = self.run_config.get(f"review_snoozed:{user_id}")
        if not isinstance(value, str):
            return None
        until = datetime.fromisoformat(value)
        if until.tzinfo is None:
            raise ValueError("Review snooze deadline must include a timezone")
        return until

    @property
    def auto_assign_asked(self) -> bool:
        """Someone asked Open SWE to find this request a reviewer."""
        return AUTO_ASSIGN_ASKED in self.run_config

    @property
    def requester_login(self) -> str:
        if self.requested_by is not None:
            return self.requested_by.github_login
        return RunConfig.parse(self.run_config).github_login or ""

    def slack_pr_link(self) -> str:
        pr = self.pull_request
        link = f"<{pr.url}|{pr.label}>"
        if "https://linear.app/" not in pr.body:
            return link
        issues: dict[tuple[str, str], str] = {}
        for block in _PR_MARKDOWN.parse(pr.body):
            in_link = False
            for token in block.children or []:
                if token.type == "link_close":
                    in_link = False
                    continue
                if token.type == "link_open":
                    in_link = True
                    match = _LINEAR_ISSUE_URL.fullmatch(str(token.attrGet("href") or ""))
                    matches = (match,) if match else ()
                elif token.type == "text" and not in_link:
                    matches = tuple(_LINEAR_ISSUE_URL.finditer(token.content))
                else:
                    continue
                for match in matches:
                    workspace, issue = match.group("workspace", "issue")
                    path = f"{workspace}/" if workspace else ""
                    issues.setdefault(
                        ((workspace or "").lower(), issue),
                        f"<https://linear.app/{path}issue/{issue}|{issue}>",
                    )
        if not issues:
            return link
        tickets = ", ".join(list(issues.values())[:3])
        overflow = f" +{len(issues) - 3} more in PR" if len(issues) > 3 else ""
        return f"{link}  ·  Linear: {tickets}{overflow}"

    async def author_mention(self) -> str:
        pr = self.pull_request
        author = await User.get(pr.author_user_id) if pr.author_user_id else None
        if author is None and pr.author.lower() in OPEN_SWE_AUTHOR_LOGINS:
            bot_user_id = ENV.SLACK_BOT_USER_ID.get()
            return f"<@{bot_user_id}>" if bot_user_id else "@robin"
        return slack_mention(author, pr.author or "the author")

    async def author_login(self) -> str:
        pr = self.pull_request
        author = await User.get(pr.author_user_id) if pr.author_user_id else None
        return (author.github_login if author else "") or pr.author

    def is_author(self, user_id: UUID, login: str) -> bool:
        pr = self.pull_request
        if pr.author_user_id is not None:
            return pr.author_user_id == user_id
        return bool(pr.author) and bool(login) and pr.author.lower() == login.lower()

    def waits_on(self, viewer: User | None) -> bool:
        """Whether this is a draft's card that only ``viewer``, its author, can still send."""
        return (
            viewer is not None
            and self.state == "open"
            and self.awaiting_ready
            and self.is_author(viewer.id, viewer.github_login)
        )

    @property
    def approvers(self) -> list[str]:
        """GitHub handles of the approvers, for display."""
        return [participant.github_login for participant in self.approvals]

    @property
    def approval_condition(self) -> str:
        """What an expedited card asks voters to okay in place of the hunks it hides."""
        return next(
            (e["guideline"] for e in self.excluded_hunks if e.get("approval_condition")), ""
        )

    @property
    def auto_approved(self) -> str:
        """What Open SWE's review judged the approval criteria already cover besides the condition."""
        return next((e["reason"] for e in self.excluded_hunks if e.get("approval_condition")), "")

    def participant(self, user_id: UUID) -> HumanReviewParticipant | None:
        return next((p for p in self.participants if p.user_id == user_id), None)

    async def recent_channel_posters(self) -> set[UUID]:
        """Linked authors of top-level review-channel messages from the last 7 days."""
        if not self.slack_channel_id:
            return set()
        channel = await SlackChannel.load(self.slack_channel_id)
        if channel is None:
            return set()
        messages = await channel.messages(limit=100)
        since = (datetime.now(UTC) - timedelta(days=7)).timestamp()
        users = await User.for_identities(
            "slack",
            {
                message.user
                for message in messages
                if message.sort_key >= since
                and (not message.thread_ts or message.thread_ts == message.ts)
                and not message.is_from_bot
                and not message.is_noise
            },
        )
        return {user.id for user in users.values()}

    @property
    def dm_origin(self) -> DmOrigin | None:
        """The review's Slack thread, which DMs about it are sent on behalf of."""
        root = self.slack_thread_ts or self.slack_message_ts
        if not self.slack_channel_id or not root:
            return None
        return DmOrigin(
            channel_id=self.slack_channel_id, thread_ts=root, subject=self.pull_request.url
        )

    async def picked_by(self, thread_id: str) -> bool:
        """Whether ``thread_id`` may pick this request's reviewer: its own thread or its Slack thread's."""
        if not thread_id:
            return False
        if self.thread_id == thread_id:
            return True
        root = self.slack_thread_ts or self.slack_message_ts
        if not self.slack_channel_id or not root:
            return False
        owner = await lookup_slack_thread_id(self.slack_channel_id, root)
        return owner == thread_id

    async def card_url(self) -> str:
        """Link to Robin's review card, if posted."""
        return await self._slack_message_url() if self.has_card else ""

    async def _slack_message_url(self) -> str:
        from openswe.slack.client import get_slack_permalink
        from openswe.slack.links import SlackLink

        channel, timestamp = self.slack_channel_id, self.slack_message_ts
        if not channel or not timestamp:
            return ""
        permalink = await get_slack_permalink(channel, timestamp)
        if permalink:
            return permalink
        return SlackLink(channel, timestamp, self.slack_thread_ts).url

    async def permalink(self, viewer: User | None = None) -> str:
        """Link to the card, watched post, or the author's own confirmation DM."""
        from openswe.slack.links import SlackLink

        if self.slack_channel_id and self.slack_message_ts:
            return await self._slack_message_url()
        channel, timestamp = self.slack_dm_channel_id, self.slack_dm_message_ts
        if (
            viewer is None
            or not channel
            or not timestamp
            or not self.is_author(viewer.id, viewer.github_login)
        ):
            return ""
        return await get_slack_permalink(channel, timestamp) or SlackLink(channel, timestamp).url

    @property
    def slack_location(self) -> tuple[str, str] | None:
        if self.slack_channel_id and self.slack_thread_ts:
            return self.slack_channel_id, self.slack_thread_ts
        return None

    @classmethod
    def _loaded(cls, statement):  # noqa: ANN001, ANN206
        return statement.options(
            selectinload(cls.participants)
            .selectinload(HumanReviewParticipant.user)
            .selectinload(User.identities),
            selectinload(cls.requested_by).selectinload(User.identities),
            selectinload(cls.pull_request).selectinload(PullRequest.threads),
        )

    @classmethod
    async def get(cls, request_id: UUID) -> Self | None:
        async with postgres.session() as session:
            return await session.scalar(cls._loaded(select(cls)).where(cls.id == request_id))

    @classmethod
    async def active_for(cls, owner: str, repo: str, number: int) -> Self | None:
        async with postgres.session() as session:
            return await session.scalar(
                cls._loaded(select(cls))
                .join(cls.pull_request)
                .join(PullRequest.repository)
                .where(
                    Repository.key == f"{owner}/{repo}".lower(),
                    PullRequest.number == number,
                    cls.state == "open",
                )
            )

    @classmethod
    async def assigned_to(cls, user_id: UUID) -> list[Self]:
        """Open review requests for which Open SWE explicitly picked this person."""
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls))
                .join(cls.pull_request)
                .join(cls.participants)
                .where(
                    cls.state == "open",
                    cls.kind.in_(("standard", "posted")),
                    PullRequest.state == "open",
                    HumanReviewParticipant.user_id == user_id,
                    HumanReviewParticipant.decision == "review",
                    HumanReviewParticipant.assigned_by_agent.is_(True),
                )
            )
            return list(rows)

    @classmethod
    async def unclaimed(cls, repositories: Collection[str]) -> list[Self]:
        """Open requests in these lowercase ``owner/repo``s nobody has signed up for or been picked for."""
        if not repositories:
            return []
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls))
                .join(cls.pull_request)
                .join(PullRequest.repository)
                .where(
                    Repository.key.in_(repositories),
                    cls.state == "open",
                    cls.kind.in_(("standard", "posted")),
                    PullRequest.state == "open",
                    ~cls.participants.any(
                        HumanReviewParticipant.decision.in_(("review", "picked"))
                    ),
                )
            )
            return list(rows)

    @classmethod
    async def is_expedited_approver(cls, owner: str, repo: str, number: int, login: str) -> bool:
        """Whether ``login`` approved the PR through its open expedited card."""
        request = await cls.active_for(owner, repo, number)
        if request is None or request.kind != "expedited":
            return False
        return login.lower() in {approver.lower() for approver in request.approvers}

    @classmethod
    async def open_in_repository(
        cls, owner: str, repo: str, *, kinds: tuple[RequestKind, ...]
    ) -> list[Self]:
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls))
                .join(cls.pull_request)
                .join(PullRequest.repository)
                .where(
                    Repository.key == f"{owner}/{repo}".lower(),
                    cls.kind.in_(kinds),
                    cls.state == "open",
                )
            )
            return list(rows)

    @classmethod
    async def open_pull_requests_before(
        cls, before: datetime, *, kinds: tuple[RequestKind, ...]
    ) -> list[tuple[str, str, int]]:
        """PRs with an open request older than ``before``, oldest first."""
        async with postgres.session() as session:
            rows = await session.execute(
                select(PullRequest.owner, PullRequest.repo, PullRequest.number)
                .join(cls.pull_request)
                .where(cls.kind.in_(kinds), cls.state == "open", cls.created_at < before)
                .group_by(PullRequest.id)
                .order_by(func.min(cls.created_at))
            )
            return [tuple(row) for row in rows]

    @classmethod
    async def superseded_on_slack(cls, pull_request_id: UUID) -> list[Self]:
        """Superseded cards for a pull request whose Slack message is still up."""
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls)).where(
                    cls.pull_request_id == pull_request_id,
                    cls.state == "superseded",
                    cls.slack_message_ts != "",
                )
            )
            return list(rows)

    @classmethod
    async def with_standing_reviews(cls, pull_request_id: UUID) -> list[Self]:
        """Closed, unmerged cards for a pull request with a GitHub review not yet dismissed."""
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls)).where(
                    cls.pull_request_id == pull_request_id,
                    cls.state.not_in(("open", "merged")),
                    cls.participants.any(HumanReviewParticipant.github_review_id.is_not(None)),
                )
            )
            return list(rows)

    @classmethod
    async def all_for_repo(cls, owner: str, repo: str) -> list[Self]:
        """Every request a repository has ever had, oldest first."""
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls))
                .join(cls.pull_request)
                .join(PullRequest.repository)
                .where(Repository.key == f"{owner}/{repo}".lower())
                .order_by(cls.created_at, cls.id)
            )
            return list(rows)

    @asynccontextmanager
    async def supplementary_rotation(
        self, policy_id: str
    ) -> AsyncIterator[tuple[Self | None, dict[str, datetime]]]:
        """Read one supplementary review's rotation history and reserve a reviewer atomically."""
        cls = type(self)
        pr = self.pull_request
        repository = f"{pr.owner}/{pr.repo}".lower()
        review = cls.run_config[SUPPLEMENTARY_REVIEWS_KEY][policy_id]
        login = review["github_login"].astext
        assigned_at = cast(review["assigned_at"].astext, DateTime(timezone=True))
        async with postgres.session() as session:
            await session.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended(f"supplementary-review:{repository}:{policy_id}", 0)
                    )
                )
            )
            row = await session.scalar(
                cls._loaded(select(cls))
                .where(cls.id == self.id)
                .with_for_update(of=cls)
                .execution_options(populate_existing=True)
            )
            rows = await session.execute(
                select(login, func.max(assigned_at))
                .join(cls.pull_request)
                .join(PullRequest.repository)
                .where(
                    Repository.key == repository,
                    login.is_not(None),
                    login != "",
                )
                .group_by(login)
            )
            before = row.event_state() if row is not None else None
            yield row, {name.lower(): at for name, at in rows if name and at is not None}
            if row is not None and row.event_state() != before:
                await row.invalidate(session)
        if row is not None and before is not None:
            await row.log_changes(before)

    @classmethod
    @asynccontextmanager
    async def reviewer_pick_turn(cls) -> AsyncIterator[bool]:
        """Whether this caller may pick a reviewer now, so each pick counts the previous one's load."""
        async with postgres.session() as session:
            yield bool(
                await session.scalar(
                    select(
                        func.pg_try_advisory_xact_lock(
                            func.hashtextextended("human-review:reviewer-pick", 0)
                        )
                    )
                )
            )

    @classmethod
    async def open_review_counts(
        cls, user_ids: Collection[UUID], *, excluding: UUID
    ) -> Counter[UUID]:
        """How many other open requests each person is reviewing or has been picked for."""
        if not user_ids:
            return Counter()
        async with postgres.session() as session:
            rows = await session.execute(
                select(HumanReviewParticipant.user_id, func.count())
                .join(cls, cls.id == HumanReviewParticipant.request_id)
                .where(
                    HumanReviewParticipant.user_id.in_(user_ids),
                    HumanReviewParticipant.decision.in_(("review", "picked")),
                    cls.state == "open",
                    cls.id != excluding,
                )
                .group_by(HumanReviewParticipant.user_id)
            )
            return Counter(dict(rows.tuples().all()))

    @classmethod
    async def card_in_thread(cls, channel_id: str, thread_ts: str) -> Self | None:
        """The Open SWE review-request card this Slack thread holds, with its pull request."""
        async with postgres.session() as session:
            return await session.scalar(
                select(cls)
                .options(selectinload(cls.pull_request))
                .where(
                    cls.kind.in_(("standard", "expedited")),
                    or_(
                        (cls.slack_channel_id == channel_id)
                        & (
                            func.coalesce(
                                func.nullif(cls.slack_thread_ts, ""), cls.slack_message_ts
                            )
                            == thread_ts
                        ),
                        (cls.slack_copy_channel_id == channel_id)
                        & (cls.slack_copy_ts == thread_ts),
                    ),
                )
                .order_by(cls.created_at.desc())
                .limit(1)
            )

    @classmethod
    async def copy_channels_for_author(cls, login: str, *, since: datetime) -> list[str]:
        """Channels other than their thread's that ``login``'s cards were sent to, newest first."""
        async with postgres.session() as session:
            rows = await session.execute(
                select(cls.slack_copy_channel_id, func.max(cls.created_at).label("used_at"))
                .join(cls.pull_request)
                .where(
                    func.lower(PullRequest.author) == login.lower(),
                    cls.slack_copy_channel_id != "",
                    cls.created_at >= since,
                )
                .group_by(cls.slack_copy_channel_id)
                .order_by(desc("used_at"))
            )
            return [channel_id for channel_id, _ in rows]

    @property
    def slack_copy(self) -> tuple[str, str] | None:
        if self.slack_copy_channel_id and self.slack_copy_ts:
            return self.slack_copy_channel_id, self.slack_copy_ts
        return None

    @property
    def sent_elsewhere(self) -> bool:
        """Also in a channel, not only its thread; a card is sent at most once."""
        return self.slack_broadcast or self.slack_copy is not None

    def event_state(self) -> dict[str, JsonValue]:
        return {
            "state": self.state,
            "head_sha": self.head_sha,
            "detail": self.detail,
            "tldr": self.tldr,
            "diff_fingerprint": self.diff_fingerprint,
            "excluded_hunks": [
                {
                    "path": hunk["path"],
                    "digest": hunk["digest"],
                    "header": hunk["header"],
                    "additions": hunk["additions"],
                    "deletions": hunk["deletions"],
                    "guideline": hunk["guideline"],
                    "reason": hunk["reason"],
                    "approval_condition": hunk.get("approval_condition", False),
                }
                for hunk in self.excluded_hunks
            ],
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "slack_thread_ts": self.slack_thread_ts,
            "slack_diff_file_id": self.slack_diff_file_id,
            "slack_channel_choices": [
                {"id": choice["id"], "name": choice["name"]}
                for choice in self.slack_channel_choices
            ],
            "auto_merge": self.auto_merge,
            "awaiting_ready": self.awaiting_ready,
            "slack_channel_id": self.slack_channel_id,
            "slack_message_ts": self.slack_message_ts,
            "slack_dm_channel_id": self.slack_dm_channel_id,
            "slack_dm_message_ts": self.slack_dm_message_ts,
            "supplementary_reviews": {
                policy: {
                    key: value
                    for key, value in state.items()
                    if key
                    in {
                        "github_login",
                        "assigned_at",
                        "github_requested",
                        "github_notified",
                        "slack_notified",
                        "dm_notified",
                        "reason",
                    }
                }
                for policy, state in self.run_config.get(SUPPLEMENTARY_REVIEWS_KEY, {}).items()
                if isinstance(state, dict)
            },
            "slack_copy_channel_id": self.slack_copy_channel_id,
            "slack_copy_ts": self.slack_copy_ts,
            "slack_broadcast": self.slack_broadcast,
            "participants": [
                {
                    "user_id": str(p.user_id),
                    "decision": p.decision,
                    "assigned_by_agent": p.assigned_by_agent,
                    "joined_at": p.joined_at.isoformat() if p.joined_at else None,
                    "github_review_id": p.github_review_id,
                    "github_review_sha": p.github_review_sha,
                    "dm_channel_id": p.dm_channel_id,
                    "dm_ts": p.dm_ts,
                }
                for p in self.participants
            ],
        }

    async def log_event(self, event_type: str, **details: JsonValue) -> None:
        """Append review activity without exposing run configuration or DM contents."""
        pr = self.pull_request
        await EventLog.append(
            "human_review",
            {
                "request_id": str(self.id),
                "kind": self.kind,
                "pull_request_url": pr.url,
                "thread_id": self.thread_id,
                "requested_by_user_id": str(self.requested_by_user_id)
                if self.requested_by_user_id
                else None,
                **details,
            },
            event_type=event_type,
            delivery_id=str(uuid7()),
            refs=EventRefs(
                github_repository=f"{pr.owner}/{pr.repo}",
                pull_request_number=pr.number,
                slack_channel_id=self.slack_channel_id,
            ),
        )

    async def log_changes(self, before: dict[str, JsonValue]) -> None:
        changes: dict[str, JsonValue] = {
            key: {"before": before.get(key), "after": value}
            for key, value in self.event_state().items()
            if before.get(key) != value
        }
        if changes:
            await self.log_event("request.updated", changes=changes)

    async def invalidate(self, session: AsyncSession) -> None:
        """Refresh dashboard readers when this request's transaction commits."""
        pr = self.pull_request
        await Topic.PULL_REQUESTS.invalidate(
            session, key=PullRequestKey.of(pr.owner, pr.repo, pr.number)
        )

    async def save(self, *, replacing_posted: Self | None = None) -> Self:
        cls = type(self)
        # A request never stored has nothing to compare against, so skip reading it back.
        previous = None if inspect(self).transient else await cls.get(self.id)
        before = previous.event_state() if previous is not None else None
        displaced = None
        displaced_before = None
        async with postgres.session() as session:
            if replacing_posted is not None:
                displaced = await session.scalar(
                    select(cls)
                    .options(selectinload(cls.participants))
                    .where(
                        cls.id == replacing_posted.id,
                        cls.pull_request_id == self.pull_request_id,
                        cls.kind == "posted",
                        cls.state == "open",
                    )
                    .with_for_update(of=cls)
                )
                if displaced is None:
                    raise PostedReviewChangedError
                if SUPPLEMENTARY_REVIEWS_KEY in displaced.run_config:
                    self.run_config = {
                        **self.run_config,
                        SUPPLEMENTARY_REVIEWS_KEY: displaced.run_config[SUPPLEMENTARY_REVIEWS_KEY],
                    }
                displaced_before = displaced.event_state()
                displaced.state = "superseded"
                displaced.detail = "replaced by a standard review"
                await session.flush()  # Free the unique open-request slot before inserting.
            session.add(self)
            await session.flush()
            stored = await session.scalar(
                cls._loaded(select(cls))
                .where(cls.id == self.id)
                .execution_options(populate_existing=True)
            )
            if stored is not None:
                await stored.invalidate(session)
        if stored is None:
            raise RuntimeError(f"human review request {self.id} vanished during save")
        if displaced is not None and displaced_before is not None:
            displaced.pull_request = stored.pull_request
            await displaced.log_changes(displaced_before)
        if before is None:
            await stored.log_event("request.created", snapshot=stored.event_state())
        else:
            await stored.log_changes(before)
        return stored

    @classmethod
    @asynccontextmanager
    async def locked(cls, request_id: UUID) -> AsyncIterator[tuple[AsyncSession, Self | None]]:
        """The row locked for update; changes made to it commit when the block exits."""
        async with postgres.session() as session:
            row = await session.scalar(
                cls._loaded(select(cls))
                .where(cls.id == request_id)
                .with_for_update(of=cls)
                .execution_options(populate_existing=True)
            )
            before = row.event_state() if row is not None else None
            yield session, row
            deleted = row is not None and (row in session.deleted or inspect(row).deleted)
            if row is not None and (deleted or row.event_state() != before):
                await row.invalidate(session)
        if row is not None and before is not None:
            if deleted:
                await row.log_event("request.discarded", snapshot=before)
            else:
                await row.log_changes(before)

    @classmethod
    @asynccontextmanager
    async def locked_post(
        cls, channel_id: str, message_ts: str
    ) -> AsyncIterator[tuple[AsyncSession, list[Self]]]:
        """Lock every PR watched on one Slack message in a stable order."""
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._loaded(select(cls))
                .where(
                    cls.kind == "posted",
                    cls.slack_channel_id == channel_id,
                    cls.slack_message_ts == message_ts,
                )
                .order_by(cls.id)
                .with_for_update(of=cls)
            )
            requests = list(rows)
            before = {row.id: row.event_state() for row in requests}
            yield session, requests
            for row in requests:
                if row.event_state() != before[row.id]:
                    await row.invalidate(session)
        for row in requests:
            await row.log_changes(before[row.id])

    async def record_pick_message(self, user_id: UUID, message: PickMessage) -> None:
        """Remember the DM that asked ``user_id`` to take their pick, so it can be edited later."""
        async with self.locked(self.id) as (_, row):
            participant = row.participant(user_id) if row is not None else None
            if participant is None:
                return
            participant.dm_channel_id = message.channel_id
            participant.dm_ts = message.ts
            participant.dm_text = message.text

    @classmethod
    async def transition(
        cls, request_id: UUID, *, expected: tuple[RequestState, ...], **changes: object
    ) -> Self | None:
        """Apply ``changes`` if the row is still in one of ``expected``; else ``None``."""
        async with cls.locked(request_id) as (_, row):
            if row is None or row.state not in expected:
                return None
            for name, value in changes.items():
                setattr(row, name, value)
            return row
