"""The parts of a conversation a backend operation can read in isolation."""

import json
from collections.abc import Callable, Iterable, Sequence
from enum import StrEnum

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from runtime_api.provenance import Provenance


class MessageView(StrEnum):
    SENDER = "sender"
    SLACK_REPLY = "slack_reply"

    def select(
        self, messages: Sequence[BaseMessage], *, input_timestamps: Callable[[object], set[str]]
    ) -> list[BaseMessage]:
        if self is MessageView.SENDER:
            return self._sender(messages)
        return self._slack_reply(messages, input_timestamps)

    @staticmethod
    def _sender(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
        latest = Provenance.latest_human(messages)
        if latest is None:
            return []
        # Only the backend resolves the login. It may need an introduction from
        # either side of the person's message, including one from a previous turn.
        selected: list[BaseMessage] = []
        if (
            latest.sender.startswith("github:")
            and latest.sender.removeprefix("github:").strip().isdigit()
            and latest.surface not in {"web", "automation"}
        ):
            selected.extend(
                message
                for message in messages
                if (intro := Provenance.of(message)) is not None
                and intro.kind == "context"
                and intro.sender == latest.sender
            )
        selected.append(HumanMessage(content="", additional_kwargs=latest.stamp()))
        return selected

    @classmethod
    def _slack_reply(
        cls, messages: Sequence[BaseMessage], input_timestamps: Callable[[object], set[str]]
    ) -> list[BaseMessage]:
        # Usage starts at the last HumanMessage, even for harness guidance.
        selected: list[BaseMessage] = []
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                break
            if isinstance(message, AIMessage):
                selected.append(
                    AIMessage(
                        content="",
                        usage_metadata=message.usage_metadata,
                        response_metadata={
                            key: message.response_metadata[key]
                            for key in ("model", "model_name", "model_id")
                            if key in message.response_metadata
                        },
                    )
                )
        selected.reverse()
        # Freshness spans all turns. Use the thread-read result shape older backends
        # already understand. This summary exists only on the operation request.
        if seen := cls.slack_timestamps(messages, input_timestamps):
            selected.append(
                ToolMessage(content=json.dumps({"human_timestamps": sorted(seen)}), tool_call_id="")
            )
        return selected

    @staticmethod
    def slack_timestamps(
        messages: Iterable[BaseMessage], input_timestamps: Callable[[object], set[str]]
    ) -> set[str]:
        """Slack inputs, thread reads and reply conflicts the run already saw."""
        seen: set[str] = set()
        for message in messages:
            content = message.content
            seen.update(input_timestamps(content))
            if not isinstance(message, ToolMessage) or not isinstance(content, str):
                continue
            # Skip large file and shell results. JSON object keys can be escaped.
            if not content.lstrip().startswith("{") or (
                "human_timestamps" not in content and "\\u" not in content
            ):
                continue
            try:
                payload = json.loads(content)
            except ValueError:
                continue
            timestamps = payload.get("human_timestamps") if isinstance(payload, dict) else None
            if isinstance(timestamps, list):
                seen.update(ts for ts in timestamps if isinstance(ts, str))
        return seen
