"""Typed construction and serialization for application-owned model inputs."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from itertools import takewhile
from typing import Any, Final, Literal, NotRequired, TypedDict
from xml.etree import ElementTree

from langchain_core.messages import BaseMessage, HumanMessage, add_notification_metadata
from runtime_api.loop import VISIBLE_FROM
from runtime_api.provenance import Provenance

INJECTED_DYNAMIC_CONTEXT_HASHES_KEY = "injected_dynamic_context_hashes"
# Written by the deepagents summarization middleware; the prompt it builds is the
# summary message followed by messages[cutoff_index:].
SUMMARIZATION_EVENT_KEY = "_summarization_event"

Surface = Literal["slack", "linear", "github", "web", "automation", "eval", "deployment"]
EntityKind = Literal["person", "channel", "system"]
MessageKind = Literal["human", "system"]


class PersonIdentity(TypedDict):
    """Everything the agent knows about one person, independent of any surface.

    The surface a message arrived on belongs to its envelope, so this block is
    identical whichever way the person reached the thread and is re-sent only
    when their own data changes.
    """

    id: str
    display_name: NotRequired[str]
    github_login: NotRequired[str]
    slack_user_id: NotRequired[str]
    commit_name: NotRequired[str]
    commit_email: NotRequired[str]
    email: NotRequired[str]
    timezone: NotRequired[str]
    open_swe_account: NotRequired[Literal["linked", "unlinked"]]
    workspace_admin: NotRequired[Literal["yes", "no"]]
    new_prs: NotRequired[Literal["as drafts", "ready for review"]]
    progress_updates: NotRequired[Literal["balanced", "detailed"]]
    standing_instructions: NotRequired[str]


class ChannelIdentity(TypedDict):
    """The conversation a message arrived in, with whatever stays true of it.

    Thread-constant data belongs here rather than in a per-turn message: the
    block is deduped by content, so the model is told once and told again only
    when something about the conversation actually changes.
    """

    id: str
    platform: str
    name: NotRequired[str]
    thread_id: NotRequired[str]
    topic: NotRequired[str]
    purpose: NotRequired[str]
    description: NotRequired[str]
    default_repo: NotRequired[str]
    web_url: NotRequired[str]
    trace_url: NotRequired[str]


class SystemIdentity(TypedDict):
    id: str
    display_name: str
    platform: NotRequired[str]
    sender_type: NotRequired[str]
    content: NotRequired[str]


Identity = PersonIdentity | ChannelIdentity | SystemIdentity


type FieldValue = str | int | float | bool
type FieldValues = Mapping[str, FieldValue | None]
# A scalar is an attribute of the envelope; a mapping is a ``Fields`` element inside it,
# and a list of mappings is one such element apiece, all with the same tag.
type EnvelopeData = Mapping[str, FieldValue | FieldValues | list[FieldValues]]


class InputMessageContext(TypedDict):
    sender_id: str
    surface: Surface
    kind: MessageKind
    channel_id: NotRequired[str]
    data: NotRequired[EnvelopeData]


class RunMessage(TypedDict):
    role: Literal["user", "system"]
    content: str | list[dict[str, Any]]
    id: NotRequired[str]
    additional_kwargs: NotRequired[dict[str, object]]


class RunInput(TypedDict):
    messages: list[RunMessage]
    files: NotRequired[dict[str, Any]]


_ENTITY_FIELDS: dict[EntityKind, tuple[str, ...]] = {
    "person": (
        "display_name",
        "github_login",
        "slack_user_id",
        "commit_name",
        "commit_email",
        "email",
        "timezone",
        "open_swe_account",
        "workspace_admin",
        "new_prs",
        "progress_updates",
        "standing_instructions",
    ),
    "channel": (
        "platform",
        "name",
        "thread_id",
        "topic",
        "purpose",
        "description",
        "default_repo",
        "web_url",
        "trace_url",
    ),
    "system": ("display_name", "platform", "sender_type", "content"),
}


def _xml_text(value: object) -> str:
    return escape(str(value), quote=False)


def _xml_attr(value: object) -> str:
    return escape(str(value), quote=True)


def split_person_id(person: PersonIdentity) -> tuple[str, str]:
    """``(platform, external id)`` from ``person["id"]``; platform may be empty."""
    platform, separator, external_id = person["id"].partition(":")
    if not separator:
        return "", person["id"]
    return platform, external_id


def _validate_entity_id(entity_id: str) -> str:
    if not isinstance(entity_id, str) or not entity_id.strip() or ":" not in entity_id:
        raise ValueError("entity id must be a non-empty namespaced identifier")
    if any(char.isspace() or char in "<>\"'" for char in entity_id):
        raise ValueError("entity id contains invalid characters")
    return entity_id


def injected_dynamic_context_hashes_from_metadata(metadata: object) -> set[str]:
    if not isinstance(metadata, dict):
        return set()
    values = metadata.get(INJECTED_DYNAMIC_CONTEXT_HASHES_KEY)
    if not isinstance(values, list):
        return set()
    return {value for value in values if isinstance(value, str) and value}


def _content_texts(content: object) -> list[str]:
    values = content if isinstance(content, list) else [content]
    return [
        text
        for value in values
        if isinstance(text := (value.get("text") if isinstance(value, dict) else value), str)
    ]


def _input_message_elements(
    content: object, *, preserve_carriage_returns: bool = False
) -> list[ElementTree.Element]:
    elements: list[ElementTree.Element] = []
    for text in _content_texts(content):
        if "<input-message" not in text:
            continue
        if preserve_carriage_returns:
            text = text.replace("\r", "&#13;")
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            continue
        elements.extend([root] if root.tag == "input-message" else root.findall(".//input-message"))
    return elements


def _envelope_body(message: ElementTree.Element) -> str:
    """The authored text of an envelope, accepting the stored ``<content>`` shape."""
    return (message.text or "").strip() or (message.findtext("content") or "").strip()


def input_message_text(content: object, *, human_only: bool = False) -> str | None:
    """The authored text carried by a serialized input message, when present."""
    texts = [
        body
        for message in _input_message_elements(content)
        if (not human_only or message.get("kind") == "human") and (body := _envelope_body(message))
    ]
    return "\n\n".join(texts) or None


def input_message_kinds(content: object) -> set[str]:
    """What a serialized input message's envelopes say they are: ``human``, ``system`` or
    ``context``. A person's message is ``human`` even when it carries no text."""
    return {kind for message in _input_message_elements(content) if (kind := message.get("kind"))}


def _reply_comment(reply: ElementTree.Element) -> str:
    if len(reply):
        return (reply.findtext("comment") or "").strip()
    lines = iter((reply.text or "").split("\n"))
    for line in lines:
        if line.startswith("comment: "):
            return line.removeprefix("comment: ").strip()
        if line == "comment:":
            return "\n".join(
                part[2:] for part in takewhile(lambda part: part.startswith("  "), lines)
            ).strip()
    return ""


def input_message_reply_comments(content: object) -> list[str]:
    """Read authored passage replies once across a message's repeated envelopes."""
    for message in _input_message_elements(content, preserve_carriage_returns=True):
        if message.get("kind") != "human":
            continue
        if comments := [
            comment for reply in message.findall("reply") if (comment := _reply_comment(reply))
        ]:
            return comments
    return []


def input_message_timestamps(content: object) -> set[str]:
    """Source-message timestamps the serialized envelopes in ``content`` carry."""
    return {
        timestamp
        for message in _input_message_elements(content)
        if (timestamp := message.get("timestamp"))
    }


# Starts the id of every message that carries an event sent to the thread, such as
# monitor output or a task report.
EVENT_MESSAGE_PREFIX: Final = "event-match:"


def delivered_event_match_ids(messages: Sequence[object]) -> set[str]:
    """Ids of the event matches whose envelopes are already among ``messages``."""
    return {
        match_id
        for message in messages
        for element in _input_message_elements(_message_content(message))
        if (match_id := element.get("event_match"))
    }


def _dynamic_context(content: object) -> tuple[tuple[str, str], str] | None:
    values = content if isinstance(content, list) else [content]
    for value in values:
        text = value.get("text") if isinstance(value, dict) else value
        if not isinstance(text, str) or "<dynamic-context" not in text:
            continue
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            continue
        if root.tag != "dynamic-context":
            continue
        claimed_hash = root.attrib.pop("hash", None)
        canonical = ElementTree.tostring(root, encoding="unicode")
        context_hash = hashlib.sha256(canonical.encode()).hexdigest()
        if claimed_hash is None or claimed_hash == context_hash:
            key = (root.get("kind", ""), root.get("id") or context_hash)
            return key, context_hash
    return None


def dynamic_context_hash(content: object) -> str | None:
    context = _dynamic_context(content)
    return context[1] if context else None


def _message_content(message: object) -> object:
    """The content of a message, whether it is a model object or its JSON form."""
    if isinstance(message, BaseMessage):
        return message.content
    if isinstance(message, Mapping):
        return message.get("content")
    return None


def dynamic_context_hashes_from_messages(messages: object) -> set[str]:
    if not isinstance(messages, (list, tuple)):
        return set()
    latest: dict[tuple[str, str], str] = {}
    for message in messages:
        context = _dynamic_context(_message_content(message))
        if context is not None:
            key, context_hash = context
            latest[key] = context_hash
    return set(latest.values())


def visible_dynamic_context_hashes(state: Mapping[str, Any]) -> set[str]:
    """Context hashes the model can still see, so the rest is reintroduced.

    Summarization replaces everything before ``cutoff_index`` with a summary, so a
    context block behind the cutoff is gone from the prompt while still sitting in
    state. Treating it as introduced is what leaves the model unable to resolve a
    sender it is still being shown messages from.
    """
    messages = state.get("messages")
    if not isinstance(messages, (list, tuple)):
        return set()
    event = state.get(SUMMARIZATION_EVENT_KEY)
    cutoff = event.get("cutoff_index") if isinstance(event, Mapping) else state.get(VISIBLE_FROM)
    if isinstance(cutoff, int) and cutoff >= 0:
        messages = messages[cutoff:]
    return dynamic_context_hashes_from_messages(messages)


@dataclass(frozen=True)
class Fields:
    """Structured data as the model reads it: one ``name: value`` line per field.

    Empty fields are left out. A value spanning lines puts nothing after the colon and indents
    each of its lines by two spaces. Entity introductions and the data an input message carries
    are an ``element`` of these lines; ``text`` is the same lines inside a message body, which
    the envelope escapes.
    """

    values: FieldValues

    def text(self) -> str:
        return self._lines(escape=False)

    def element(self, tag: str, attributes: Mapping[str, str] | None = None) -> str:
        opening = " ".join(
            [
                _validate_name(tag),
                *(f'{_validate_name(k)}="{_xml_attr(v)}"' for k, v in (attributes or {}).items()),
            ]
        )
        body = self._lines(escape=True)
        return f"<{opening}>\n{body}\n</{tag}>" if body else f"<{opening}></{tag}>"

    def _lines(self, *, escape: bool) -> str:
        lines: list[str] = []
        for name, value in self.values.items():
            if value is None or value == "":
                continue
            text = _xml_text(value) if escape else str(value)
            if "\n" in text:
                indented = "\n".join(f"  {line}" for line in text.split("\n"))
                lines.append(f"{name}:\n{indented}")
            else:
                lines.append(f"{name}: {text}")
        return "\n".join(lines)


def _validate_name(name: str) -> str:
    if not name.replace("_", "").replace("-", "").isalnum():
        raise ValueError(f"invalid structured data field: {name}")
    return name


def _entity_message(identity: Identity, kind: EntityKind) -> RunMessage:
    entity_id = _validate_entity_id(identity["id"])
    fields = Fields({field: identity.get(field) for field in _ENTITY_FIELDS[kind]})  # type: ignore[misc]
    return {
        "role": "user",
        "content": fields.element("dynamic-context", {"kind": kind, "id": entity_id}),
        "additional_kwargs": Provenance(kind="context", sender=entity_id).stamp(),
    }


def run_context(context_id: str, guidance: str) -> str:
    """Guidance for the run that can change between turns, kept out of the system prompt.

    The latest block with each ``context_id`` is the one in force, so it is added
    again only when it changes or the model no longer sees it.
    """
    body = guidance.strip().replace("]]>", "]]]]><![CDATA[>")
    return (
        f'<dynamic-context kind="run" id="{_xml_attr(context_id)}">'
        f"<![CDATA[\n{body}\n]]></dynamic-context>"
    )


def person_introduction(person: PersonIdentity) -> RunMessage:
    return _entity_message(person, "person")


def channel_introduction(channel: ChannelIdentity) -> RunMessage:
    return _entity_message(channel, "channel")


def system_introduction(system: SystemIdentity) -> RunMessage:
    return _entity_message(system, "system")


def _serialize_message(text: str, context: InputMessageContext) -> str:
    sender_id = _validate_entity_id(context["sender_id"])
    attributes = [
        f'sender="{_xml_attr(sender_id)}"',
        f'surface="{context["surface"]}"',
        f'kind="{context["kind"]}"',
    ]
    channel_id = context.get("channel_id")
    if channel_id:
        attributes.insert(1, f'channel="{_xml_attr(_validate_entity_id(channel_id))}"')
    children: list[str] = []
    for name, value in context.get("data", {}).items():
        if isinstance(value, Mapping):
            children.append(Fields(value).element(name))
        elif isinstance(value, list):
            children.extend(Fields(item).element(name) for item in value)
        else:
            attributes.append(f'{_validate_name(name)}="{_xml_attr(value)}"')
    body = "\n".join([_xml_text(text), *children])
    return f"<input-message {' '.join(attributes)}>\n{body}\n</input-message>"


def _structured_content(
    content: str | list[dict[str, Any]], context: InputMessageContext
) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return _serialize_message(content, context)
    blocks: list[dict[str, Any]] = []
    for block in content:
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            blocks.append({**block, "text": _serialize_message(block["text"], context)})
        else:
            blocks.append(block)
    # The envelope names the sender and holds data elements, so a message without
    # text still needs one.
    if not any(block.get("type") == "text" for block in content):
        blocks.append({"type": "text", "text": _serialize_message("", context)})
    return blocks


def human_input(content: str | list[dict[str, Any]], context: InputMessageContext) -> RunMessage:
    if context["kind"] != "human":
        raise ValueError("human_input requires kind='human'")
    return {
        "role": "user",
        "content": _structured_content(content, context),
        "additional_kwargs": Provenance.received(
            context["kind"],
            context["sender_id"],
            context["surface"],
            channel=context.get("channel_id"),
            data=context.get("data"),
        ).stamp(),
    }


def system_input(content: str | list[dict[str, Any]], context: InputMessageContext) -> RunMessage:
    if context["kind"] != "system":
        raise ValueError("system_input requires kind='system'")
    structured = _structured_content(content, context)
    message = add_notification_metadata(
        HumanMessage(content=structured if isinstance(structured, str) else [*structured]),
        source=context["sender_id"],
    )
    return {
        "role": "user",
        "content": structured,
        "additional_kwargs": Provenance.received(
            context["kind"],
            context["sender_id"],
            context["surface"],
            channel=context.get("channel_id"),
            data=context.get("data"),
        ).stamp(message.additional_kwargs),
    }


def build_input_messages(
    content: str | list[dict[str, Any]],
    context: InputMessageContext,
    *,
    channels: list[ChannelIdentity] | None = None,
    systems: list[SystemIdentity] | None = None,
    injected_dynamic_context_hashes: set[str] | None = None,
) -> list[RunMessage]:
    injected = (
        injected_dynamic_context_hashes if injected_dynamic_context_hashes is not None else set()
    )
    messages: list[RunMessage] = []
    introductions = [
        *(channel_introduction(channel) for channel in channels or []),
        *(system_introduction(system) for system in systems or []),
    ]
    for message in introductions:
        context_hash = dynamic_context_hash(message["content"])
        if context_hash is None or context_hash in injected:
            continue
        messages.append(message)
        injected.add(context_hash)
    if context["kind"] == "human":
        messages.append(human_input(content, context))
    else:
        messages.append(system_input(content, context))
    return messages


def build_run_input(
    content: str | list[dict[str, Any]],
    context: InputMessageContext,
    *,
    channels: list[ChannelIdentity] | None = None,
    systems: list[SystemIdentity] | None = None,
    injected_dynamic_context_hashes: set[str] | None = None,
    files: dict[str, Any] | None = None,
) -> RunInput:
    result: RunInput = {
        "messages": build_input_messages(
            content,
            context,
            channels=channels,
            systems=systems,
            injected_dynamic_context_hashes=injected_dynamic_context_hashes,
        )
    }
    if files is not None:
        result["files"] = files
    return result
