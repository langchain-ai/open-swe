"""A thread's transcript as the ACP session updates that show it.

The transcript sends a record again whenever it changes, and a dropped stream or a reread
history sends what a client already has. ACP updates only append, so each message's text
is sent once, as what it gained since; a tool call is announced once, then updated with
what changed.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final, Literal

from pydantic import JsonValue

from acp.schema import (
    AgentMessageChunk,
    AgentPlanUpdate,
    AgentThoughtChunk,
    ContentToolCallContent,
    FileEditToolCallContent,
    ImageContentBlock,
    PlanEntry,
    SessionUpdateCompactionUpdate,
    TextContentBlock,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    UserMessageChunk,
)
from openswe.acp.transcript import (
    CustomEvent,
    DataBlock,
    DeltaEvent,
    InterruptItem,
    Item,
    MessageItem,
    TextBlock,
    ToolCallItem,
    Turn,
    TurnHeader,
)
from openswe.input_messages import (
    dynamic_context_hash,
    input_message_kinds,
    input_message_text,
)

type SessionUpdate = (
    AgentMessageChunk
    | AgentThoughtChunk
    | UserMessageChunk
    | ToolCallStart
    | ToolCallProgress
    | AgentPlanUpdate
    | SessionUpdateCompactionUpdate
)
type ToolKind = Literal[
    "read", "edit", "delete", "move", "search", "execute", "think", "fetch", "switch_mode", "other"
]
type ToolStatus = Literal["pending", "in_progress", "completed", "failed"]

# Bookkeeping calls the dashboard never shows either.
_HIDDEN_TOOLS: Final = frozenset({"confirming_completion", "no_op"})
_PLAN_TOOL: Final = "write_todos"
_EDIT_TOOLS: Final = frozenset({"write_file", "edit_file", "str_replace", "write", "edit", "patch"})
_EXECUTE_TOOLS: Final = frozenset(
    {"execute", "background_execute", "bash", "shell", "run_terminal_cmd"}
)
_SEARCH_TOOLS: Final = frozenset({"glob", "grep", "web_search", "search"})
_FETCH_TOOLS: Final = frozenset({"fetch", "fetch_url", "http_request"})
_READ_TOOLS: Final = frozenset({"read_file", "read", "ls"})
_TOOL_STATUS: Final[dict[str, ToolStatus]] = {
    "in_progress": "pending",
    "awaiting_approval": "pending",
    "running": "in_progress",
    "completed": "completed",
    "error": "failed",
    "incomplete": "failed",
    "discarded": "failed",
}
_COMPACTION_STATUS: Final = {
    "started": "in_progress",
    "completed": "completed",
    "skipped": "cancelled",
    "failed": "failed",
}
_PLAN_STATUS: Final[dict[str, Literal["pending", "in_progress", "completed"]]] = {
    "pending": "pending",
    "in_progress": "in_progress",
    "completed": "completed",
}
# A tool's output past this many characters is cut, as a client shows it folded anyway.
_OUTPUT_CHARS: Final = 16_000
_TITLE_CHARS: Final = 120


@dataclass
class _ToolCallShown:
    title: str
    status: ToolStatus
    content: list[ContentToolCallContent | FileEditToolCallContent]
    locations: list[ToolCallLocation]
    raw_input: JsonValue


@dataclass
class TranscriptProjection:
    """What one client has been shown of a thread, and the updates that show it the rest.

    ``own_messages`` holds the ids of messages this client sent, which it shows itself.
    """

    compaction: bool
    own_messages: set[str] = field(default_factory=set)
    # item id -> block index -> (part, text so far)
    _blocks: dict[str, dict[int, tuple[str, str]]] = field(default_factory=dict)
    # (item id, part) -> the text sent of that part, its blocks joined
    _sent: dict[tuple[str, str], str] = field(default_factory=dict)
    _users_shown: set[str] = field(default_factory=set)
    _tool_calls: dict[str, _ToolCallShown] = field(default_factory=dict)
    _plan: list[PlanEntry] | None = None

    def history(self, turns_oldest_first: list[Turn]) -> Iterator[SessionUpdate]:
        """A thread's turns, as one client opening it is shown them."""
        for turn in turns_oldest_first:
            yield from self.turn(turn)
            for item in turn.items:
                yield from self.item(item)

    def turn(self, turn: TurnHeader) -> Iterator[SessionUpdate]:
        for message in turn.inputs:
            yield from self._user_message(message)

    def item(self, item: Item) -> Iterator[SessionUpdate]:
        if isinstance(item, MessageItem):
            if item.role == "user":
                yield from self._user_message(item)
            elif item.role == "assistant" and item.id is not None:
                self._blocks[item.id] = {
                    index: (block.type, block.text)
                    for index, block in enumerate(item.content)
                    if isinstance(block, TextBlock)
                }
                yield from self._assistant_text(item.id)
        elif isinstance(item, ToolCallItem):
            yield from self._tool_call(item)
        elif isinstance(item, InterruptItem):
            return

    def delta(self, delta: DeltaEvent) -> Iterator[SessionUpdate]:
        if delta.part == "args":
            # A call's arguments show once they parse, as its item sends them.
            return
        blocks = self._blocks.setdefault(delta.item_id, {})
        part, text = blocks.get(delta.index, (delta.part, ""))
        blocks[delta.index] = (part, self._extended(text, delta.offset, delta.text))
        yield from self._assistant_text(delta.item_id)

    def custom(self, event: CustomEvent) -> Iterator[SessionUpdate]:
        data = event.data
        if not self.compaction or not isinstance(data, dict):
            return
        if data.get("type") != "conversation_offloading":
            return
        status = _COMPACTION_STATUS.get(str(data.get("status")))
        if status is not None:
            yield SessionUpdateCompactionUpdate(compaction_id=event.turn_id, status=status)

    @staticmethod
    def _extended(text: str, offset: int, added: str) -> str:
        """``text`` with ``added`` written at ``offset`` UTF-16 code units, as the
        transcript measures it, what ``text`` already has kept."""
        encoded = text.encode("utf-16-le")
        if offset * 2 > len(encoded):
            # Text this reader never got; what follows is still the message's.
            return text + added
        extended = encoded[: offset * 2].decode("utf-16-le", errors="ignore") + added
        return extended if len(extended) > len(text) else text

    def _user_message(self, message: MessageItem) -> Iterator[SessionUpdate]:
        """A message a person sent, as they wrote it. Robin wraps each in an envelope
        naming its sender; envelopes of system notices, and the context entities Robin
        sends the model, are the model's alone, as the dashboard leaves them out."""
        if message.role != "user" or message.id is None:
            return
        if message.id in self._users_shown or message.id in self.own_messages:
            return
        self._users_shown.add(message.id)
        texts: list[JsonValue] = [
            {"type": "text", "text": block.text}
            for block in message.content
            if isinstance(block, TextBlock) and block.type == "text"
        ]
        if dynamic_context_hash(texts) is not None:
            return
        enveloped = any(
            isinstance(block, TextBlock) and "<input-message" in block.text
            for block in message.content
        )
        if enveloped:
            if "human" not in input_message_kinds(texts):
                return
            text = input_message_text(texts, human_only=True)
        else:
            text = "".join(block.text for block in message.content if isinstance(block, TextBlock))
        if text:
            yield UserMessageChunk(
                content=TextContentBlock(type="text", text=text), message_id=message.id
            )
        for block in message.content:
            if isinstance(block, DataBlock) and block.type == "image" and block.base64:
                yield UserMessageChunk(
                    content=ImageContentBlock(
                        type="image",
                        data=block.base64,
                        mime_type=block.mime_type or "image/png",
                        uri=block.url,
                    ),
                    message_id=message.id,
                )

    def _assistant_text(self, item_id: str) -> Iterator[SessionUpdate]:
        blocks = self._blocks.get(item_id, {})
        for part in ("reasoning", "text"):
            text = "".join(text for index, (p, text) in sorted(blocks.items()) if p == part)
            sent = self._sent.get((item_id, part), "")
            if len(text) <= len(sent):
                continue
            self._sent[(item_id, part)] = text
            if not text.startswith(sent):
                # Rewritten under the client, as a retried model call does; it keeps what
                # it was shown.
                continue
            chunk = TextContentBlock(type="text", text=text[len(sent) :])
            if part == "reasoning":
                yield AgentThoughtChunk(content=chunk, message_id=item_id)
            else:
                yield AgentMessageChunk(content=chunk, message_id=item_id)

    def _tool_call(self, item: ToolCallItem) -> Iterator[SessionUpdate]:
        call = RobinToolCall(item)
        if item.id is None or call.name in _HIDDEN_TOOLS:
            return
        if call.name == _PLAN_TOOL:
            yield from self._plan_update(call.args)
            return
        shown = _ToolCallShown(
            title=call.title,
            status=_TOOL_STATUS[item.status],
            content=[*call.edits, *call.output],
            locations=call.locations,
            raw_input=item.args if call.parsed else None,
        )
        before = self._tool_calls.get(item.id)
        self._tool_calls[item.id] = shown
        if before is None:
            yield ToolCallStart(
                tool_call_id=item.id,
                title=shown.title,
                name=call.name or None,
                kind=call.kind,
                status=shown.status,
                content=shown.content or None,
                locations=shown.locations or None,
                raw_input=shown.raw_input,
            )
        elif shown != before:
            yield ToolCallProgress(
                tool_call_id=item.id,
                title=shown.title if shown.title != before.title else None,
                status=shown.status if shown.status != before.status else None,
                content=shown.content if shown.content != before.content else None,
                locations=shown.locations if shown.locations != before.locations else None,
                raw_input=shown.raw_input if shown.raw_input != before.raw_input else None,
            )

    def _plan_update(self, args: dict[str, JsonValue]) -> Iterator[SessionUpdate]:
        todos = args.get("todos")
        if not isinstance(todos, list):
            return
        entries = [
            PlanEntry(
                content=str(todo.get("content", "")),
                priority="medium",
                status=_PLAN_STATUS.get(str(todo.get("status")), "pending"),
            )
            for todo in todos
            if isinstance(todo, dict)
        ]
        if entries != self._plan:
            self._plan = entries
            yield AgentPlanUpdate(entries=entries)


class RobinToolCall:
    """One of Robin's tool calls as a client shows it: named and sorted as the dashboard
    names and sorts it, with the edit it makes and the files it touches."""

    def __init__(self, item: ToolCallItem) -> None:
        self.item = item
        self.name = item.name or ""
        # Arguments read only once they parse; while they stream, they are JSON text.
        self.parsed = isinstance(item.args, dict)
        self.args: dict[str, JsonValue] = item.args if isinstance(item.args, dict) else {}

    @property
    def kind(self) -> ToolKind:
        lowered = self.name.lower()
        if lowered.startswith("mcp_"):
            return "other"
        if lowered == "task":
            return "think"
        if lowered in _EDIT_TOOLS or any(word in lowered for word in ("edit", "write", "replace")):
            return "edit"
        if lowered in _EXECUTE_TOOLS:
            return "execute"
        if lowered in _FETCH_TOOLS:
            return "fetch"
        if lowered in _SEARCH_TOOLS:
            return "search"
        if lowered in _READ_TOOLS or "read" in lowered:
            return "read"
        return "other"

    @property
    def title(self) -> str:
        args = self.args
        if self.name == "task" and isinstance(description := args.get("description"), str):
            return self._first_line(description) or self._humanized
        path = next(
            (value for key in ("path", "file_path", "target_file") if (value := args.get(key))),
            None,
        )
        if isinstance(path, str) and path.strip():
            return f"{self._humanized} {path.strip()}"
        for key in ("command", "pattern", "url", "query"):
            if isinstance(value := args.get(key), str) and value.strip():
                return self._first_line(value)
        return self._humanized

    @property
    def path(self) -> str | None:
        path = self.args.get("file_path", self.args.get("path"))
        return path if isinstance(path, str) and path.startswith("/") else None

    @property
    def edits(self) -> list[FileEditToolCallContent]:
        path = self.path
        if path is None:
            return []
        if self.name == "edit_file":
            old, new = self.args.get("old_string"), self.args.get("new_string")
            if isinstance(old, str) and isinstance(new, str):
                return [FileEditToolCallContent(type="diff", path=path, old_text=old, new_text=new)]
        if self.name == "write_file" and isinstance(content := self.args.get("content"), str):
            return [
                FileEditToolCallContent(type="diff", path=path, old_text=None, new_text=content)
            ]
        return []

    @property
    def locations(self) -> list[ToolCallLocation]:
        path = self.path
        return [ToolCallLocation(path=path)] if path is not None else []

    @property
    def output(self) -> list[ContentToolCallContent]:
        """What the call answered, unless its edit already shows it."""
        if self.item.output is None or self.edits:
            return []
        text = "".join(block.text for block in self.item.output if isinstance(block, TextBlock))
        if not text:
            return []
        if len(text) > _OUTPUT_CHARS:
            text = f"{text[:_OUTPUT_CHARS]}\n…"
        return [
            ContentToolCallContent(type="content", content=TextContentBlock(type="text", text=text))
        ]

    @property
    def _humanized(self) -> str:
        words = self.name.removeprefix("mcp_").replace("_", " ").strip()
        return words[:1].upper() + words[1:] if words else "Tool call"

    @staticmethod
    def _first_line(text: str) -> str:
        return text.strip().split("\n", 1)[0][:_TITLE_CHARS]
