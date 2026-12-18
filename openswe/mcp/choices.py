"""Choices an MCP server asks a thread's owner to make before it answers a call.

Google's Workspace MCP servers leave protected content, such as an email from outside
the organization, out of a result (``DATA_PROTECTION_POLICY``) unless the caller answers
a form with one choice: Allow once, Always allow or Don't allow. A managed tools call in
a thread's run says it can answer forms. When the server asks a choice the owner has not
made, the call stops and a card asks the owner: in the web thread view, and in the
thread's Slack thread when it has one. Their answer (``ChoiceAnswer``) stores the choice
in the thread's metadata and starts a run, whose call answers the server with it once.
"""

import hashlib
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Self
from uuid import UUID

from fastmcp.client.elicitation import ElicitResult
from langgraph.config import get_config
from mcp_types import ElicitRequestFormParams, ElicitRequestParams
from pydantic import JsonValue
from sqlalchemy import text

from openswe.database.postgres import transaction
from openswe.run_config import RunConfig
from openswe.slack.blocks import Block, actions, block_payload, button, escape, section
from openswe.slack.client import get_active_slack_thread, post_slack_thread_reply_with_ts
from openswe.threads.store import THREADS
from openswe.utils.time import now_iso

BUTTON_TYPE = "mcp_choice"
_KEY = "mcp_choices"
_PENDING = "pending"
_CHOSEN = "chosen"
_MAX_RECORDS = 20
# Slack shows at most 25 buttons in one actions block.
_MAX_OPTIONS = 25

type ChoiceRecord = dict[str, JsonValue]


class ChoiceAskedError(RuntimeError):
    """Stops an MCP call at a choice its thread's owner has not made."""


@dataclass(frozen=True)
class McpChoice:
    """A form whose one field is a choice between a few options, asked by one tool call."""

    tool: str
    message: str
    field: str
    # Each option's value and title.
    options: tuple[tuple[str, str], ...]
    fingerprint: str

    @classmethod
    def of(
        cls, tool: str, arguments: Mapping[str, object], params: ElicitRequestParams
    ) -> Self | None:
        """The choice ``params`` asks of a ``tool`` call, if it is one."""
        if not isinstance(params, ElicitRequestFormParams):
            return None
        properties = params.requested_schema.get("properties")
        if not isinstance(properties, Mapping) or len(properties) != 1:
            return None
        ((field, schema),) = properties.items()
        if not isinstance(schema, Mapping) or schema.get("type") != "string":
            return None
        options = cls._options(schema)
        if not options or len(options) > _MAX_OPTIONS:
            return None
        # The same call asking the same question is the same choice when a run calls again.
        digest = hashlib.sha256(
            json.dumps(
                [tool, arguments, params.message, field, options], sort_keys=True, default=str
            ).encode()
        ).hexdigest()[:32]
        return cls(tool, params.message, str(field), options, digest)

    @staticmethod
    def _options(schema: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
        one_of = schema.get("oneOf")
        if isinstance(one_of, list):
            options = [
                (item["const"], str(item.get("title") or item["const"]))
                for item in one_of
                if isinstance(item, Mapping) and isinstance(item.get("const"), str)
            ]
            return tuple(options) if len(options) == len(one_of) else ()
        enum = schema.get("enum")
        if isinstance(enum, list) and all(isinstance(value, str) for value in enum):
            names = schema.get("enumNames")
            titles = names if isinstance(names, list) and len(names) == len(enum) else enum
            return tuple((value, str(title)) for value, title in zip(enum, titles, strict=True))
        return ()

    @property
    def record(self) -> ChoiceRecord:
        return {
            "status": _PENDING,
            "tool": self.tool,
            "message": self.message,
            "options": [list(option) for option in self.options],
            "requested_at": now_iso(),
        }

    def blocks(self, thread_id: str) -> list[Block]:
        return [
            section(
                f"`{escape(self.tool)}` needs your choice before it answers:\n"
                f">{escape(self.message)}"
            ),
            actions(
                *(
                    button(
                        title,
                        action_id=f"open_swe_option_select_mcp_choice_{index}",
                        value=json.dumps(
                            {
                                "type": BUTTON_TYPE,
                                "action": value,
                                "fingerprint": self.fingerprint,
                                "thread_id": thread_id,
                            }
                        ),
                    )
                    for index, (value, title) in enumerate(self.options)
                )
            ),
        ]


@dataclass(frozen=True)
class McpChoices:
    """The choices MCP servers asked one thread's owner, kept in the thread's metadata."""

    thread_id: str

    async def ask(self, choice: McpChoice) -> bool:
        """Record that the owner is asked ``choice``; whether they weren't asked already."""
        async with self._locked() as records:
            if records.get(choice.fingerprint, {}).get("status") == _PENDING:
                return False
            records[choice.fingerprint] = choice.record
            await self._save(records)
            return True

    async def pending(self) -> dict[str, ChoiceRecord]:
        """The questions the owner has not answered, by fingerprint."""
        return {
            fingerprint: record
            for fingerprint, record in (await self._records()).items()
            if record.get("status") == _PENDING
        }

    async def take(self, fingerprint: str) -> str | None:
        """The owner's choice for ``fingerprint``, which answers one call only."""
        if (await self._records()).get(fingerprint, {}).get("status") != _CHOSEN:
            return None
        async with self._locked() as records:
            record = records.get(fingerprint, {})
            choice = record.get("choice")
            if record.get("status") != _CHOSEN or not isinstance(choice, str):
                return None
            del records[fingerprint]
            await self._save(records)
            return choice

    async def choose(
        self, fingerprint: str, value: str, chosen_by: UUID
    ) -> tuple[ChoiceRecord, bool] | None:
        """Store the owner's choice; the record and whether this changed it, or ``None``
        when no such question is open."""
        async with self._locked() as records:
            record = records.get(fingerprint)
            if record is None:
                return None
            if record.get("status") != _PENDING:
                return record, False
            if McpChoices.title(record, value) is None:
                return None
            record.update(
                status=_CHOSEN, choice=value, chosen_by=str(chosen_by), chosen_at=now_iso()
            )
            await self._save(records)
            return record, True

    @staticmethod
    def options(record: ChoiceRecord) -> list[tuple[str, str]]:
        """The value and title of each option the card offered."""
        options = record.get("options")
        return [
            (str(option[0]), str(option[1]))
            for option in (options if isinstance(options, list) else [])
            if isinstance(option, list) and len(option) == 2
        ]

    @staticmethod
    def title(record: ChoiceRecord, value: str) -> str | None:
        """The title the card showed for ``value``; ``None`` when it offered no such option."""
        return dict(McpChoices.options(record)).get(value)

    async def _records(self) -> dict[str, ChoiceRecord]:
        thread = await THREADS.get(self.thread_id, fresh=True)
        raw = thread.metadata.get(_KEY) if thread is not None else None
        if not isinstance(raw, dict):
            return {}
        return {key: dict(value) for key, value in raw.items() if isinstance(value, dict)}

    @asynccontextmanager
    async def _locked(self) -> AsyncGenerator[dict[str, ChoiceRecord]]:
        async with transaction() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"{_KEY}:{self.thread_id}"},
            )
            yield await self._records()

    async def _save(self, records: dict[str, ChoiceRecord]) -> None:
        newest = sorted(records.items(), key=lambda item: str(item[1].get("requested_at", "")))
        await THREADS.update(self.thread_id, {_KEY: dict(newest[-_MAX_RECORDS:])})


class ChoiceAsker:
    """Answers the forms one managed tools call is asked, from its thread owner's choices."""

    def __init__(
        self,
        choices: McpChoices,
        slack: Mapping[str, JsonValue] | None,
        tool: str,
        arguments: Mapping[str, object],
    ) -> None:
        self.choices = choices
        self.slack = slack
        self.tool = tool
        self.arguments = arguments
        # The call stopped at a choice the owner was asked to make.
        self.asked = False
        # The server asked the person to open a link, which is how managed tools asks
        # them to connect a service.
        self.connect = False

    @classmethod
    def for_run(cls, tool: str, arguments: Mapping[str, object]) -> Self | None:
        """An asker for a call in a thread's run, else ``None``."""
        try:
            cfg = RunConfig.from_config(get_config())
        except RuntimeError:
            return None
        if not cfg.thread_id:
            return None
        slack = cfg.slack_thread.dump() if cfg.slack_thread is not None else None
        return cls(McpChoices(cfg.thread_id), slack, tool, arguments)

    async def __call__(
        self, message: str, _response_type: object, params: ElicitRequestParams, _context: object
    ) -> ElicitResult:
        if not isinstance(params, ElicitRequestFormParams):
            self.connect = True
            raise ChoiceAskedError
        choice = McpChoice.of(self.tool, self.arguments, params)
        if choice is None:
            # No card asks this form, so the server goes on without the answer.
            return ElicitResult(action="decline")
        chosen = await self.choices.take(choice.fingerprint)
        if chosen is not None:
            return ElicitResult(action="accept", content={choice.field: chosen})
        if await self.choices.ask(choice):
            await self._post(choice)
        self.asked = True
        raise ChoiceAskedError

    async def _post(self, choice: McpChoice) -> None:
        """Ask in the thread's Slack thread too, if it has one; the web thread view always
        shows the question."""
        if self.slack is None:
            return
        thread_id = self.choices.thread_id
        active = await get_active_slack_thread(thread_id, self.slack)
        channel_id = active.get("channel_id") if active else None
        thread_ts = active.get("thread_ts") if active else None
        if not isinstance(channel_id, str) or not isinstance(thread_ts, str):
            return
        await post_slack_thread_reply_with_ts(
            channel_id,
            thread_ts,
            f"{choice.tool} needs your choice: {choice.message}",
            blocks=block_payload(choice.blocks(thread_id)),
            agent_thread_id=thread_id,
        )
