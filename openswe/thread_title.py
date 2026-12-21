import asyncio
import contextvars
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Self
from uuid import UUID

from langchain_anthropic import ChatAnthropic
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field, ValidationError

from openswe.input_messages import dynamic_context_hash, human_input, input_message_text
from openswe.prompts import prompt
from openswe.slack.blocks import block_payload
from openswe.slack.breakout_links import breakout_root_blocks
from openswe.slack.client import append_slack_web_link_footer, update_slack_message
from openswe.slack.http import SlackRequestError
from openswe.source_context import SourceContext
from openswe.users import User
from openswe.utils.dashboard_links import dashboard_thread_url
from openswe.utils.tracing import traced_where_called

logger = logging.getLogger(__name__)

MAX_TITLE_INPUT_CHARS = 8_000
TITLE_GENERATION_MAX_TOKENS = 256
ANTHROPIC_TITLE_GENERATION_MAX_TOKENS = 1024
TITLE_REQUEST_TIMEOUT_SECONDS = 60.0
TITLE_REQUEST_MAX_RETRIES = 1
TITLE_PERSISTENCE_TIMEOUT_SECONDS = 10
_background_tasks: set[asyncio.Task[None]] = set()
_inflight_thread_ids: set[str] = set()


class _ThreadTitle(BaseModel):
    title: str = Field(description="Thread title that follows the title rules")


@dataclass(frozen=True)
class ThreadTitleStyle:
    """How a thread is titled: Robin's terse default, or its starter's own instructions."""

    instructions: str = ""

    @classmethod
    async def for_user(cls, user_id: UUID | None) -> Self:
        if user_id is None:
            return cls()
        try:
            user = await User.get(user_id)
        except Exception:
            logger.warning("Could not load thread title instructions", exc_info=True)
            return cls()
        return cls(user.typed_preferences.thread_title_instructions) if user else cls()

    @property
    def system_prompt(self) -> str:
        return prompt("thread-title", instructions=self.instructions)

    async def generate(self, model: BaseChatModel, title_input: str, *, thread_id: str) -> str:
        system_prompt = self.system_prompt
        subject = HumanMessage(content=title_input)
        # Empty callbacks keep title tokens out of the thread's message stream.
        config: RunnableConfig = {
            "callbacks": [],
            "run_name": "thread-title",
            "metadata": {"thread_id": thread_id},
        }
        try:
            structured = (
                model.with_structured_output(_ThreadTitle, include_raw=True, method="json_schema")
                if isinstance(model, ChatAnthropic)
                else model.with_structured_output(_ThreadTitle, include_raw=True)
            )
            result = await structured.ainvoke(
                [SystemMessage(content=system_prompt), subject], config=config
            )
            if not isinstance(result, dict):
                return ""
            if result["raw"].response_metadata.get("normalized_finish_reason") == "length":
                logger.warning(
                    "Thread title exceeded its token budget; retrying as text",
                    extra={"thread_id": thread_id},
                )
            elif (error := result["parsing_error"]) is not None:
                raise error
            else:
                parsed = result["parsed"]
                return self.normalize(parsed.title) if isinstance(parsed, _ThreadTitle) else ""
        except OutputParserException, ValidationError:
            logger.warning(
                "Thread title extraction failed; retrying as text",
                extra={"thread_id": thread_id},
                exc_info=True,
            )

        response = await model.ainvoke(
            [SystemMessage(content=system_prompt + "\n\n" + prompt("thread-title-plain")), subject],
            config=config,
        )
        if response.response_metadata.get("normalized_finish_reason") == "length":
            logger.warning(
                "Thread title text retry exceeded its token budget; keeping the original title",
                extra={"thread_id": thread_id},
            )
            return ""
        return self.normalize(response.text)

    @staticmethod
    def normalize(title: str) -> str:
        return " ".join(title.strip().strip("`\"'").split()).rstrip(".")


def _thread_metadata(thread: Any) -> dict[str, Any]:
    if isinstance(thread, Mapping):
        metadata = thread.get("metadata")
    else:
        metadata = getattr(thread, "metadata", None)
    return dict(metadata) if isinstance(metadata, Mapping) else {}


def _title_input(messages: Sequence[BaseMessage]) -> str | None:
    texts: list[str] = []
    for message in reversed(messages):
        if dynamic_context_hash(message.content) is not None:
            continue
        text = (input_message_text(message.content) or message.text).strip()
        if text:
            texts.append(text)
    transcript = "\n\n".join(texts)
    return transcript[:MAX_TITLE_INPUT_CHARS] if transcript else None


def _breakout_title_input(request: str, conversation: str) -> str:
    """A breakout inherits its source thread's transcript, including requests other
    breakouts took, so the title names its own opening request and reads the rest only
    to resolve what that request refers to."""
    return (
        f"Request to title:\n{request}\n\n"
        "Earlier messages, newest first, for context only:\n"
        f"{conversation}"
    )


async def generate_and_store_thread_title(
    *,
    thread_id: str,
    conversation: str,
    model: BaseChatModel,
    client: Any,
    user_id: UUID | None = None,
) -> None:
    """Title the thread in the style its starter, ``user_id``, chose."""
    thread = await client.threads.get(thread_id=thread_id)
    metadata = _thread_metadata(thread)
    expected_title = metadata.get("title")
    title_seed = metadata.get("title_seed")
    if (
        metadata.get("source") not in {"dashboard", "slack"}
        or not isinstance(title_seed, str)
        or expected_title != title_seed
    ):
        return

    breakout = SourceContext.from_metadata(metadata).slack_thread
    if breakout and breakout.breakout_root_suffix is not None:
        conversation = _breakout_title_input(title_seed, conversation)
    title_input = human_input(
        conversation,
        {
            "sender_id": "person:title-subject",
            "surface": "automation",
            "kind": "human",
        },
    )["content"]
    if not isinstance(title_input, str):
        return
    style = await ThreadTitleStyle.for_user(user_id)
    title = await style.generate(model, title_input, thread_id=thread_id)
    if not title:
        return

    try:
        async with asyncio.timeout(TITLE_PERSISTENCE_TIMEOUT_SECONDS):
            latest = await client.threads.get(thread_id=thread_id)
            latest_metadata = _thread_metadata(latest)
            if (
                latest_metadata.get("title") != expected_title
                or latest_metadata.get("title_seed") != title_seed
            ):
                return
            await client.threads.update(
                thread_id=thread_id,
                metadata={"title": title, "title_seed": None},
            )

            latest = await client.threads.get(thread_id=thread_id)
            context = SourceContext.from_metadata(_thread_metadata(latest))
            if (
                (ref := context.slack_thread)
                and ref.location
                and ref.breakout_root_suffix is not None
            ):
                try:
                    root_text = f"`/breakout`: {title}{ref.breakout_root_suffix}"
                    await update_slack_message(
                        *ref.location,
                        append_slack_web_link_footer(root_text, dashboard_thread_url(thread_id)),
                        blocks=block_payload(
                            breakout_root_blocks(root_text, dashboard_thread_url(thread_id))
                        ),
                        unfurl_links=False,
                        unfurl_media=False,
                    )
                except SlackRequestError as exc:
                    raise RuntimeError(f"Slack breakout title update failed: {exc.code}") from exc
    except Exception:
        logger.warning(
            "Thread title persistence failed", extra={"thread_id": thread_id}, exc_info=True
        )


def schedule_thread_title_generation(
    *,
    thread_id: str,
    messages: Sequence[BaseMessage],
    model: BaseChatModel,
    client: Any,
    user_id: UUID | None = None,
) -> None:
    conversation = _title_input(messages)
    if conversation is None or thread_id in _inflight_thread_ids:
        return
    _inflight_thread_ids.add(thread_id)

    async def run() -> None:
        try:
            await generate_and_store_thread_title(
                thread_id=thread_id,
                conversation=conversation,
                model=model,
                client=client,
                user_id=user_id,
            )
        except Exception:
            logger.warning(
                "Thread title generation failed", extra={"thread_id": thread_id}, exc_info=True
            )
        finally:
            _inflight_thread_ids.discard(thread_id)

    # A fresh context, not the caller's: an inherited context carries LangGraph's
    # stream writer, and this call's structured-output chunks would then be
    # emitted into the run's message stream — rendering as a bogus assistant
    # message and derailing the client's assembly of every later chunk.
    task = asyncio.get_running_loop().create_task(
        traced_where_called(run()), context=contextvars.Context()
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
