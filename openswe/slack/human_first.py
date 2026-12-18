"""The unanswered automatic turn in a Slack listening thread, ordered by Slack timestamps."""

import re
from datetime import timedelta
from typing import Final, Self

from pydantic import BaseModel
from runtime_api.slack import AUTOMATIC_TURN, SlackMessage
from sqlalchemy.ext.asyncio import AsyncSession

from openswe import event_claims
from openswe.database import postgres
from openswe.run_config import RunConfig
from openswe.slack.client import slack_thread_mutation_lock
from openswe.slack.records import SlackThread, lookup_slack_run_message_mapping

_STARTING_SCOPE: Final = "slack_automatic_turn_starting"
_STARTING_TTL: Final = timedelta(minutes=2)


class ListeningTurn(BaseModel):
    """Persisted watermarks for one Slack thread; zero means the event has not happened."""

    offered: int = 0
    agent_thread_id: str = ""
    run_id: str = ""
    replied: bool = False
    latest_human_reply: int = 0
    latest_mention: int = 0
    stood_down: int = 0

    @property
    def quiet(self) -> bool:
        return self.stood_down > self.latest_mention

    def blocks(self, trigger: int) -> bool:
        return self.quiet or trigger <= self.stood_down or trigger < self.latest_mention


class SlackHumanFirst:
    """Coordinate intake, run handoff and first reply under the Slack thread's lock."""

    def __init__(self, channel_id: str, thread_ts: str) -> None:
        self.channel_id = channel_id
        self.thread_ts = thread_ts
        self.location = (channel_id, thread_ts)

    @classmethod
    def of_run(cls, config: RunConfig) -> Self | None:
        if config.source == "slack" and config.slack_thread and config.slack_thread.location:
            return cls(*config.slack_thread.location)
        return None

    @staticmethod
    def timestamp(ts: str) -> int:
        match = re.fullmatch(r"([0-9]{1,16})\.([0-9]{1,6})", ts)
        return int(match[1]) * 1_000_000 + int(match[2].ljust(6, "0")) if match else 0

    def _start_key(self, trigger: int) -> str:
        return f"{self.channel_id}:{self.thread_ts}:{trigger}"

    async def _read(self, session: AsyncSession | None = None) -> ListeningTurn:
        row = await SlackThread.find(*self.location, session=session)
        return (
            ListeningTurn.model_validate(row.listening_turn, strict=True)
            if row and row.listening_turn
            else ListeningTurn()
        )

    async def _save(self, state: ListeningTurn, session: AsyncSession) -> None:
        await SlackThread.record_listening_turn(*self.location, state.model_dump(), session=session)

    async def observe_message(self, message: SlackMessage, bot_user_id: str) -> bool:
        """Apply a new human message and return whether automatic triggers are suppressed."""
        if (
            not message.user_id
            or message.user_id == bot_user_id
            or message.bot_id
            or message.bot_app_id
            or message.subtype not in {"", "file_share", "thread_broadcast"}
        ):
            return False
        return await self.observe(
            message.message_ts,
            reply_thread_ts=message.reply_thread_ts,
            explicit=message.explicit_mention,
        )

    async def quiet(self) -> bool:
        return (await self._read()).quiet

    async def observe(self, message_ts: str, *, reply_thread_ts: str, explicit: bool) -> bool:
        ts = self.timestamp(message_ts)
        if not ts or (
            not explicit
            and not (reply_thread_ts == self.thread_ts and ts > self.timestamp(self.thread_ts))
        ):
            return False
        from openswe.threads.runtimes import RUNTIMES

        async with slack_thread_mutation_lock(*self.location):
            async with postgres.session() as session:
                state = await self._read(session)
                if explicit:
                    if ts > state.latest_mention:
                        state.latest_mention = ts
                        await self._save(state, session)
                    return False
                changed = ts > state.latest_human_reply
                state.latest_human_reply = max(ts, state.latest_human_reply)
                if not (
                    not state.replied
                    and 0 < state.offered < ts
                    and state.latest_mention < ts
                    and (state.quiet or state.offered > state.stood_down)
                ):
                    if changed:
                        await self._save(state, session)
                    return state.quiet
            runtime = RUNTIMES.mda_runtime
            if state.run_id:
                run = await runtime.run(state.agent_thread_id, state.run_id)
                matching = [run] if run is not None else []
            else:
                runs = await runtime.recent_runs(state.agent_thread_id)
                matching = [
                    run for run in runs if run.metadata.get(AUTOMATIC_TURN) == state.offered
                ]
            cancel = [run.run_id for run in matching if run.active]
            async with postgres.session() as session:
                if cancel or (
                    not matching
                    and await event_claims.held(
                        _STARTING_SCOPE,
                        self._start_key(state.offered),
                        connection=await session.connection(),
                    )
                ):
                    changed |= ts > state.stood_down
                    state.stood_down = max(ts, state.stood_down)
                if changed:
                    await self._save(state, session)
        for run_id in cancel:
            if not await RUNTIMES.mda_runtime.cancel(state.agent_thread_id, run_id):
                raise RuntimeError(f"Could not interrupt Slack automatic run {run_id}")
        return state.quiet

    async def offer(self, trigger: int, thread_id: str) -> bool:
        """Admit the automatic turn or stand down if a reply arrived during preparation."""
        async with slack_thread_mutation_lock(*self.location), postgres.session() as session:
            state = await self._read(session)
            if state.blocks(trigger) or trigger < state.offered:
                return False
            if trigger == state.offered:
                return not (state.replied or state.run_id) and state.agent_thread_id == thread_id
            if state.latest_human_reply > max(trigger, state.latest_mention):
                state.stood_down = state.latest_human_reply
                await self._save(state, session)
                return False
            await event_claims.claim(
                _STARTING_SCOPE,
                self._start_key(trigger),
                ttl=_STARTING_TTL,
                connection=await session.connection(),
            )
            state.offered = trigger
            state.agent_thread_id = thread_id
            state.run_id = ""
            state.replied = False
            await self._save(state, session)
            return True

    async def starts(self, trigger: int, run_id: str | None) -> bool:
        """Reject a run cancelled during handoff, before its first model call."""
        async with slack_thread_mutation_lock(*self.location), postgres.session() as session:
            state = await self._read(session)
            await event_claims.release(
                _STARTING_SCOPE, self._start_key(trigger), connection=await session.connection()
            )
            if (
                state.offered != trigger
                or state.blocks(trigger)
                or (state.run_id and state.run_id != run_id)
            ):
                return False
            if run_id is not None and not state.run_id:
                state.run_id = run_id
                await self._save(state, session)
            return True

    async def can_post(self, trigger: int, run_id: str | None) -> bool:
        """Check the first reply while the caller holds the Slack thread's mutation lock."""
        state = await self._read()
        if state.offered == trigger:
            return (not state.run_id or state.run_id == run_id) and trigger > state.stood_down
        if run_id is None:
            return False
        receipt = await lookup_slack_run_message_mapping(self.channel_id, run_id)
        return bool(
            receipt
            and receipt.message_ts
            and receipt.thread_ts == self.thread_ts
            and self.timestamp(receipt.message_ts) > trigger
        )

    async def posted(self, trigger: int) -> None:
        """Keep the Slack receipt before releasing the Slack thread's mutation lock."""
        async with postgres.session() as session:
            state = await self._read(session)
            if state.offered == trigger and not state.replied:
                state.replied = True
                await self._save(state, session)
