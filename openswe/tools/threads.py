"""Discover, inspect, and manage Open SWE threads."""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, ClassVar, Literal
from xml.etree import ElementTree

from fastapi import HTTPException
from langchain_core.messages import BaseMessage
from langgraph.config import get_config
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from runtime_api.provenance import Provenance
from runtime_api.tool_messages import MessageView

from openswe.agent_api.tool_state import StateKeys
from openswe.audit_logs.tools import audit_tool
from openswe.dashboard.admin import is_admin
from openswe.dashboard.oauth import enforce_github_login_gate
from openswe.dashboard.options import SUPPORTED_MODEL_IDS, SUPPORTED_MODELS, model_supports_effort
from openswe.github.pull_requests import PullRequest
from openswe.invocation import resolve_invocation_id
from openswe.message_queue import QueuedMessage
from openswe.prompts import prompt
from openswe.run_config import RunConfig
from openswe.schedules import store as schedules
from openswe.slack.allowed_bots import authorized_slack_bot_run
from openswe.slack.client import parse_github_pr_url, parse_slack_thread_url
from openswe.slack.records import lookup_slack_link_thread_id
from openswe.slack.workflow_approval_cards import share_workflow_approval
from openswe.threads import final_message, plan_api
from openswe.threads import routes as thread_routes
from openswe.threads.final_message import message_content as _message_content
from openswe.threads.final_message import message_kind as _message_kind
from openswe.threads.final_message import plain_message_text as _plain_message_text
from openswe.threads.final_message import value as _value
from openswe.threads.handlers import (
    admin_cancel_dashboard_thread,
    cancel_dashboard_thread,
    get_dashboard_thread,
    resolve_dashboard_thread,
)
from openswe.threads.identity import ThreadIdentity
from openswe.threads.listing import (
    SIDEBAR_ORDERS,
    SidebarThreadOrderBody,
    list_dashboard_threads_page,
)
from openswe.threads.pins import THREAD_PINS
from openswe.threads.plan_store import get_plan_content, list_plan_comments
from openswe.threads.proxy import proxy_dashboard_thread_commands
from openswe.threads.runs import start_dashboard_thread
from openswe.threads.store import THREADS
from openswe.threads.summary import (
    SURFACED_SOURCES,
    assert_thread_postable,
    thread_is_owner,
    thread_is_unlisted,
    thread_source,
)
from openswe.threads.workflow_approval import (
    WORKFLOW_APPROVAL_PENDING,
    get_workflow_push_approvals,
    workflow_push_approval_responses,
)
from openswe.tools.mcp_exposure import expose_mcp
from openswe.trace_metadata import RunOrigin
from openswe.users import User
from openswe.users.authorization import allowed_logins, allowed_orgs
from openswe.utils.dashboard_handoff import RELAYED_FROM_KEY
from openswe.utils.dashboard_links import (
    dashboard_plan_url,
    dashboard_thread_id,
    dashboard_thread_url,
)
from openswe.utils.html_artifact import HtmlArtifact
from openswe.utils.json_types import as_json_object, thread_metadata
from openswe.utils.langsmith import (
    LangSmithCostUnavailable,
    get_langsmith_thread_cost,
    get_open_swe_thread_id_from_langsmith,
    parse_langsmith_locator,
)
from openswe.utils.thread_ops import langgraph_client
from openswe.utils.thread_participants import PARTICIPANT_LOGINS_KEY, participant_logins

logger = logging.getLogger(__name__)

ThreadState = Annotated[dict[str, object] | None, StateKeys(messages=MessageView.SENDER)]
ThreadScope = Literal["all", "interactive", "automation"]
ThreadAction = Literal[
    "send_message",
    "rename",
    "cancel",
    "admin_cancel",
    "resolve",
    "unresolve",
    "mark_read",
    "mark_unread",
    "add_plan_comment",
    "delete_plan_comment",
    "update_plan",
    "share_workflow_approval",
]
PlanFormat = Literal["html", "markdown"]
_MAX_MESSAGE_CHARS = 20_000
_MAX_TITLE_CHARS = 80
_MAX_COMMENT_CHARS = 20_000
_MAX_DETAIL_MESSAGE_CHARS = 4_000
_MAX_TRANSCRIPT_MESSAGES = 100
_MAX_TRANSCRIPT_CHARS = 50_000
_MAX_RUNS = 25
_MAX_INSPECTION_CONTENT_CHARS = 50_000
_MAX_PLAN_COMMENTS = 100
_MAX_PLAN_CHARS = 500_000
_NO_ACTOR = "No verified triggering user is available"
_NO_READER = f"Thread lookup was unavailable. {_NO_ACTOR}"
_NO_WRITER = (
    f"{_NO_ACTOR}. Automation runs can read threads with list_threads and get_thread "
    "but cannot message, manage, or start them; to send a result to the automation's "
    "creator, DM them with slack_post_message."
)


@dataclass(frozen=True)
class _Actor:
    login: str
    email: str | None
    name: str
    # An automation reading threads on its own run; it has no participant threads.
    automation: bool = False

    @property
    def session(self) -> dict[str, Any]:
        identity = ThreadIdentity(self.login)
        return {
            "sub": self.login,
            "email": self.email,
            "name": self.name,
            **(
                {"provider": "langsmith", "user_id": str(identity.user_id)}
                if identity.user_id
                else {}
            ),
        }

    @property
    def admin(self) -> bool:
        return (
            not self.automation
            and ThreadIdentity(self.login).github_login is not None
            and is_admin(self.email, login=self.login)
        )


def _config() -> dict[str, Any]:
    try:
        config = get_config()
    except Exception:
        return {}
    return as_json_object(config)


class _ReadGate:
    """The GitHub login gate as only `get_thread` and `list_threads` ask it.

    A login that passed is not checked with GitHub again for ``PASS_FOR``. GitHub's
    webhook for a change to who is in the org or reaches what drops every pass
    (``forget``), so someone removed from the org is refused at their next read; were the
    webhook lost, they could keep reading threads through those two tools for at most
    ``PASS_FOR`` after their last check. Each read still checks the thread itself
    (``assert_thread_readable``), which lets an admin read other people's private threads,
    so ``_actor`` never asks this for an admin. Everything that writes asks
    ``enforce_github_login_gate`` every time.

    Only the pass is kept, in the cache the replicas share, as when GitHub was asked. A
    refusal or a failed check is never kept, and a cache that cannot answer means GitHub
    is asked.
    """

    PASS_FOR: ClassVar[timedelta] = timedelta(seconds=60)
    CACHE_TIMEOUT: ClassVar[float] = 0.25
    FORGET_TIMEOUT: ClassVar[float] = 2.0
    # When ``forget`` last ran. A pass GitHub was asked for before then may predate the
    # change that dropped it, so it does not count; the mark outlives every such pass.
    FORGOTTEN_AT_KEY: ClassVar[str] = "openswe:thread-read-gate-forgotten-at:v1"
    FORGOTTEN_AT_FOR: ClassVar[timedelta] = timedelta(minutes=10)
    # Replicas' clocks disagree a little, so a pass asked for this soon before a
    # ``forget`` does not count either.
    CLOCK_SKEW_MS: ClassVar[int] = 5_000

    @classmethod
    async def enforce(cls, login: str) -> None:
        key = cls._key(login)
        cached = await cls._passed_recently(key)
        logger.info("Thread read gate asked", extra={"gate_cached": cached})
        if cached:
            return
        asked_at_ms = cls._now_ms()
        await enforce_github_login_gate(login)
        await cls._remember_pass(key, asked_at_ms)

    @classmethod
    async def forget(cls) -> None:
        """Drop everyone's pass. Raises when the shared cache cannot be told."""
        from langgraph_api.cache import cache_set

        async with asyncio.timeout(cls.FORGET_TIMEOUT):
            await cache_set(cls.FORGOTTEN_AT_KEY, cls._now_ms(), cls.FORGOTTEN_AT_FOR)

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    @staticmethod
    def _key(login: str) -> str:
        """One entry per login and allowlist, so a changed allowlist asks GitHub again."""
        gate = json.dumps([login.strip().lower(), allowed_logins(), allowed_orgs()])
        return f"openswe:thread-read-gate:v2:{hashlib.sha256(gate.encode()).hexdigest()}"

    @classmethod
    async def _passed_recently(cls, key: str) -> bool:
        from langgraph_api.cache import cache_get

        try:
            async with asyncio.timeout(cls.CACHE_TIMEOUT):
                asked_at_ms, forgotten_at_ms = await asyncio.gather(
                    cache_get(key), cache_get(cls.FORGOTTEN_AT_KEY)
                )
        except Exception:
            logger.warning("Thread read gate cache read failed", exc_info=True)
            return False
        if not isinstance(asked_at_ms, int) or isinstance(asked_at_ms, bool):
            return False
        return not (
            isinstance(forgotten_at_ms, int) and forgotten_at_ms + cls.CLOCK_SKEW_MS >= asked_at_ms
        )

    @classmethod
    async def _remember_pass(cls, key: str, asked_at_ms: int) -> None:
        from langgraph_api.cache import cache_set

        try:
            async with asyncio.timeout(cls.CACHE_TIMEOUT):
                await cache_set(key, asked_at_ms, cls.PASS_FOR)
        except Exception:
            logger.warning("Thread read gate cache write failed", exc_info=True)


async def forget_thread_read_passes() -> None:
    """Make `get_thread` and `list_threads` ask GitHub about everyone again."""
    await _ReadGate.forget()


async def _actor(state: Mapping[str, Any] | None = None, *, reading: bool = False) -> _Actor | None:
    """The triggering user, once the login gate lets them in.

    Only ``_reader`` passes ``reading``, which accepts a login's recent pass (``_ReadGate``).
    """
    config = _config()
    configurable = as_json_object(config.get("configurable"))
    email_value = configurable.get("user_email")
    email = email_value.strip() if isinstance(email_value, str) and email_value.strip() else None
    cfg = RunConfig.parse(configurable)
    if not cfg.github_linked:
        if not cfg.user_id:
            return None
        identity = ThreadIdentity(f"user:{cfg.user_id}")
        try:
            await identity.authorize()
        except HTTPException:
            return None
        user = await identity.user()
        if user is None:
            return None
        return _Actor(
            login=identity.subject, email=email, name=user.display_name or identity.subject
        )
    login_value = configurable.get("github_login")
    login = login_value.strip() if isinstance(login_value, str) and login_value.strip() else None
    if not login:
        login = await User.login_for_email(email)
    if not login:
        return None
    try:
        current_login = await _latest_state_github_login(state)
        if current_login and current_login.lower() != login.lower():
            login = current_login
            email = None
        # An admin reads other people's private threads, so an admin's pass is never kept.
        kept_pass = reading and not is_admin(email, login=login)
        await (_ReadGate.enforce(login) if kept_pass else enforce_github_login_gate(login))
    except HTTPException:
        return None
    return _Actor(login=login, email=email, name=login)


async def _reader(state: Mapping[str, Any] | None = None) -> _Actor | None:
    """Who reads threads: the triggering user, else the automation or allowed bot running this."""
    if actor := await _actor(state, reading=True):
        return actor
    cfg = RunConfig.parse(_config().get("configurable"))
    if record := await schedules.authorized_schedule_run(cfg):
        return _Actor(
            login=f"system:schedule:{record['id']}",
            email=None,
            name=record.get("name") or "Automation",
            automation=True,
        )
    if bot := await authorized_slack_bot_run(cfg):
        return _Actor(
            login=f"system:slack-bot:{bot.team_id}:{bot.bot_id}",
            email=None,
            name=bot.name,
            automation=True,
        )
    return None


async def resolve_thread_actor(state: Mapping[str, object] | None = None) -> _Actor | None:
    return await _actor(state)


def _failure(error: str, *, status_code: int | None = None) -> dict[str, Any]:
    response: dict[str, Any] = {"success": False, "error": error}
    if status_code is not None:
        response["status_code"] = status_code
    return response


def _http_failure(exc: HTTPException) -> dict[str, Any]:
    detail = exc.detail if isinstance(exc.detail, str) else "thread operation failed"
    return _failure(detail, status_code=exc.status_code)


def _web_link(item: Mapping[str, Any]) -> str | None:
    thread_id = item.get("id")
    return dashboard_thread_url(thread_id) if isinstance(thread_id, str) else None


def _langsmith_identifiers(trace_url: Any, locator: str | None = None) -> dict[str, Any]:
    trusted = parse_langsmith_locator(trace_url) if isinstance(trace_url, str) else None
    supplied = parse_langsmith_locator(locator) if locator else None
    supplied_run_id = locator.strip() if locator and _looks_uuid(locator) else None
    return {
        "trace_url": trace_url if trusted else None,
        "thread_id": trusted.id if trusted and trusted.kind == "thread" else None,
        "run_id": supplied.id if supplied and supplied.kind == "run" else supplied_run_id,
    }


def _slack_identifiers(locator: str | None) -> dict[str, str] | None:
    parsed = parse_slack_thread_url(locator or "")
    if parsed is None:
        return None
    return {"url": locator or "", "channel_id": parsed[0], "thread_ts": parsed[1]}


def _list_item(item: Mapping[str, Any], *, locator: str | None = None) -> dict[str, Any]:
    result = dict(item)
    result.pop("messages", None)
    result.pop("sandboxId", None)
    result["webUrl"] = _web_link(item)
    langsmith = _langsmith_identifiers(item.get("traceUrl"), locator)
    if any(value is not None for value in langsmith.values()):
        result["langsmith"] = langsmith
    if slack := _slack_identifiers(locator):
        result["slack"] = slack
    return result


async def _compact_list_item(item: Mapping[str, object]) -> dict[str, object]:
    result = {key: item.get(key) for key in ("id", "status", "createdAt", "updatedAt", "title")}
    result["webUrl"] = _web_link(item)
    pr = item.get("pr")
    result["pr"] = (
        {key: pr.get(key) for key in ("url", "number", "state")}
        if isinstance(pr, Mapping)
        else None
    )
    messages = item.get("messages")
    listed = item.get("finalMessage")
    outcome = (
        listed
        if isinstance(listed, str) and listed
        else final_message.of(messages if isinstance(messages, list) else [])
    )
    thread_id = item.get("id")
    if outcome is None and isinstance(thread_id, str):
        # Recorded as a run settles; only a thread none has settled since reads its history.
        thread_state = await THREADS.state(thread_id, select=["values.messages"])
        outcome = final_message.of(_state_messages(thread_state))
    result["final_message"] = outcome[: final_message.LIMIT] if outcome else None
    return result


def _exact_locator_filters(
    *,
    participant: str | None,
    all_users: bool,
    resolved: bool | None,
    viewed: bool | None,
    source: str | None,
    status: str | None,
    scope: ThreadScope,
    automation_id: str | None,
    admin_threads: bool | None,
) -> list[str]:
    filters = []
    if participant:
        filters.append("participant")
    if all_users:
        filters.append("all_users")
    if resolved is not None:
        filters.append("resolved")
    if viewed is not None:
        filters.append("viewed")
    if source:
        filters.append("source")
    if status:
        filters.append("status")
    if scope != "all":
        filters.append("scope")
    if automation_id:
        filters.append("automation_id")
    if admin_threads is not None:
        filters.append("admin_threads")
    return filters


@expose_mcp()
async def list_threads(
    participant: str | None = None,
    all_users: bool = False,
    limit: int = 25,
    offset: int = 0,
    resolved: bool | None = None,
    viewed: bool | None = None,
    source: str | None = None,
    status: str | None = None,
    query: str | None = None,
    scope: ThreadScope = "all",
    automation_id: str | None = None,
    admin_threads: bool | None = None,
    summary_only: bool | None = None,
    state: ThreadState = None,
) -> dict[str, Any]:
    """Implement the `list_threads` tool."""
    actor = await _reader(state)
    if actor is None:
        return _failure(_NO_READER)
    requested = (
        participant.strip() if isinstance(participant, str) and participant.strip() else None
    )
    if requested and all_users:
        return _failure("participant and all_users cannot be used together")
    if scope not in {"all", "interactive", "automation"}:
        return _failure("scope must be all, interactive, or automation")

    compact = summary_only if summary_only is not None else scope == "automation"
    normalized_query = query.strip() if isinstance(query, str) else ""
    exact_locator = (
        parse_langsmith_locator(normalized_query) is not None
        or parse_slack_thread_url(normalized_query) is not None
        or (dashboard_thread_id(normalized_query) is not None and "/" in normalized_query)
    )
    if exact_locator or _looks_uuid(normalized_query):
        incompatible = _exact_locator_filters(
            participant=requested,
            all_users=all_users,
            resolved=resolved,
            viewed=viewed,
            source=source,
            status=status,
            scope=scope,
            automation_id=automation_id,
            admin_threads=admin_threads,
        )
        if incompatible:
            return _failure(
                "Exact thread locators cannot be combined with filters: " + ", ".join(incompatible)
            )
        try:
            resolved_locator = await _authorized_locator(normalized_query, actor)
        except HTTPException as exc:
            if exc.status_code != 404 or exact_locator:
                return _http_failure(exc)
        except Exception:
            logger.exception("Could not list thread locator %s", normalized_query)
            return _failure("Could not list threads")
        else:
            if isinstance(resolved_locator, dict):
                return resolved_locator
            _, summary = resolved_locator
            try:
                item = (
                    await _compact_list_item(summary)
                    if compact
                    else _list_item(summary, locator=normalized_query)
                )
            except Exception:
                logger.exception(
                    "Could not load thread outcome", extra={"thread_id": summary.get("id")}
                )
                return _failure("Could not list threads")
            return {
                "success": True,
                "items": [item],
                "limit": 1,
                "offset": 0,
                "has_more": False,
            }

    pr_ref = parse_github_pr_url(normalized_query)
    include_all = all_users or (requested is None and (admin_threads is True or actor.automation))
    filtered = any(
        value is not None
        for value in (requested, automation_id, admin_threads, resolved, viewed, source, status)
    )
    page = None
    linked = []
    if pr_ref and include_all and not filtered and scope == "all":
        try:
            linked = await _linked_pr_items(pr_ref.owner, pr_ref.repo, pr_ref.number, actor)
        except Exception:
            logger.exception("Could not list linked PR threads")
            return _failure("Could not list threads")
        if linked:
            limit = min(max(limit, 1), 100)
            offset = max(offset, 0)
            page = {
                "items": linked[offset : offset + limit],
                "limit": limit,
                "offset": offset,
                "hasMore": len(linked) > offset + limit,
            }
    search_query = pr_ref.url if pr_ref else normalized_query or None
    filter_participant_login = (
        requested if requested and requested.lower() != actor.login.lower() else None
    )
    if page is None:
        try:
            page = await list_dashboard_threads_page(
                actor.login,
                email=actor.email,
                limit=limit,
                offset=offset,
                include_all=include_all,
                resolved=resolved,
                viewed=viewed,
                source=source,
                status=status,
                query=search_query,
                scope=scope,
                automation_id=automation_id,
                filter_participant_login=filter_participant_login,
                surfaced_only=True,
                include_private=await _private_thread_context(actor),
                admin_threads=admin_threads,
            )
        except HTTPException as exc:
            return _http_failure(exc)
        except Exception:
            logger.exception("Could not list threads")
            return _failure("Could not list threads")
    page_items = page.get("items", [])
    items = (
        [item for item in page_items if isinstance(item, Mapping)]
        if isinstance(page_items, list)
        else []
    )
    if pr_ref and not linked:
        items = [item for item in items if _summary_matches_pr(item, pr_ref.url)]
    try:
        if compact:
            results = []
            for start in range(0, len(items), 8):
                async with asyncio.TaskGroup() as tasks:
                    batch = [
                        tasks.create_task(_compact_list_item(item))
                        for item in items[start : start + 8]
                    ]
                results.extend(task.result() for task in batch)
        else:
            results = [_list_item(item) for item in items]
    except Exception:
        logger.exception("Could not load thread outcomes")
        return _failure("Could not list threads")
    return {
        "success": True,
        "items": results,
        "limit": page.get("limit"),
        "offset": page.get("offset"),
        "has_more": page.get("hasMore", False),
    }


def _message_timestamp(message: Any) -> str | None:
    created_at = _value(message, "created_at")
    if created_at is not None:
        return str(created_at)
    response_metadata = _value(message, "response_metadata")
    if isinstance(response_metadata, Mapping):
        metadata_created_at = response_metadata.get("created_at")
        if metadata_created_at is not None:
            return str(metadata_created_at)
    return None


def _state_messages(state: Any) -> list[Any]:
    values = _value(state, "values")
    messages = values.get("messages") if isinstance(values, Mapping) else None
    return messages if isinstance(messages, list) else []


def _last_user_message(state: Any) -> dict[str, Any] | None:
    for message in reversed(_state_messages(state)):
        kind = _message_kind(message)
        if not isinstance(message, (Mapping, BaseMessage)) or kind not in {"human", "user"}:
            continue
        content = _message_content(message)
        text = _plain_message_text(content)
        if not text:
            continue
        truncated = len(text) > _MAX_DETAIL_MESSAGE_CHARS
        return {
            "text": text[:_MAX_DETAIL_MESSAGE_CHARS],
            "truncated": truncated,
            "sender_id": provenance.sender if (provenance := Provenance.of(message)) else None,
            "timestamp": _message_timestamp(message),
        }
    return None


def _message_id(message: Any) -> str | None:
    value = _value(message, "id")
    return str(value) if value else None


def _last_assistant_message(state: object) -> dict[str, object] | None:
    for message in reversed(_state_messages(state)):
        if _message_kind(message) not in {"ai", "assistant"}:
            continue
        text = _plain_message_text(_message_content(message))
        if text:
            return {
                "text": text[-_MAX_DETAIL_MESSAGE_CHARS:],
                "truncated": len(text) > _MAX_DETAIL_MESSAGE_CHARS,
                "timestamp": _message_timestamp(message),
            }
    return None


def _transcript(state: Any) -> dict[str, Any]:
    messages = _state_messages(state)
    visible: list[dict[str, Any]] = []
    omitted = 0
    used_chars = 0
    for message in reversed(messages):
        kind = _message_kind(message)
        if kind not in {"human", "user", "ai", "assistant"}:
            omitted += 1
            continue
        content = _message_content(message)
        text = _plain_message_text(content)
        if not text:
            omitted += 1
            continue
        if len(visible) >= _MAX_TRANSCRIPT_MESSAGES or used_chars >= _MAX_TRANSCRIPT_CHARS:
            omitted += 1
            continue
        remaining = _MAX_TRANSCRIPT_CHARS - used_chars
        returned_text = text[-min(_MAX_DETAIL_MESSAGE_CHARS, remaining) :]
        visible.append(
            {
                "id": _message_id(message),
                "role": "user" if kind in {"human", "user"} else "assistant",
                "text": returned_text,
                "truncated": len(returned_text) < len(text),
                "sender_id": provenance.sender if (provenance := Provenance.of(message)) else None,
                "timestamp": _message_timestamp(message),
            }
        )
        used_chars += len(returned_text)
    return {
        "messages": list(reversed(visible)),
        "message_count": len(messages),
        "returned_count": len(visible),
        "omitted_count": omitted,
        "truncated": omitted > 0 or any(item["truncated"] for item in visible),
    }


def _state_summary(state: Any) -> dict[str, Any]:
    tasks = _value(state, "tasks")
    next_nodes = _value(state, "next")
    return {
        "checkpoint_id": str(checkpoint_id)
        if (checkpoint_id := _value(state, "checkpoint_id"))
        else None,
        "created_at": str(created_at) if (created_at := _value(state, "created_at")) else None,
        "next": [str(node) for node in next_nodes] if isinstance(next_nodes, (list, tuple)) else [],
        "task_count": len(tasks) if isinstance(tasks, (list, tuple)) else 0,
        "message_count": len(_state_messages(state)),
    }


async def _latest_state_github_login(state: Mapping[str, object] | None) -> str | None:
    messages = state.get("messages") if isinstance(state, Mapping) else None
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        provenance = Provenance.of(message)
        if provenance is None or not provenance.human:
            continue
        sender_id = provenance.sender
        if sender_id.startswith("github:"):
            login = sender_id.removeprefix("github:").strip()
            if not login.isdigit():
                return login or None
            if provenance.surface in {"web", "automation"}:
                return login
            for context_message in reversed(messages):
                introduced = Provenance.of(context_message)
                if introduced is None or introduced.kind != "context":
                    continue
                if introduced.sender != sender_id:
                    continue
                context_content = _message_content(context_message)
                blocks = context_content if isinstance(context_content, list) else [context_content]
                for block in blocks:
                    text = _value(block, "text") if isinstance(block, Mapping) else block
                    if not isinstance(text, str):
                        continue
                    try:
                        context = ElementTree.fromstring(text)
                    except ElementTree.ParseError:
                        continue
                    for line in (context.text or "").splitlines():
                        field, separator, value = line.partition(":")
                        if field == "github_login" and separator and value.strip():
                            return value.strip()
            try:
                user = await User.for_identity("github", login)
            except Exception as exc:
                logger.warning(
                    "Could not resolve GitHub sender",
                    extra={"sender_id": sender_id},
                    exc_info=True,
                )
                raise HTTPException(403, _NO_ACTOR) from exc
            if user is None or not user.github_login:
                raise HTTPException(403, _NO_ACTOR)
            return user.github_login
        return None
    return None


def _run_detail(run: Any) -> dict[str, Any] | None:
    if run is None:
        return None
    run_id = _value(run, "run_id") or _value(run, "id")
    status = _value(run, "status")
    return {
        "id": str(run_id) if run_id else None,
        "status": status.lower() if isinstance(status, str) else None,
        "created_at": str(created) if (created := _value(run, "created_at")) else None,
        "updated_at": str(updated) if (updated := _value(run, "updated_at")) else None,
    }


def _run_history(runs: list[Any]) -> dict[str, Any]:
    returned = [detail for run in runs[:_MAX_RUNS] if (detail := _run_detail(run)) is not None]
    return {
        "runs": returned,
        "returned_count": len(returned),
        "limit": _MAX_RUNS,
        "truncated": len(runs) > _MAX_RUNS,
    }


def _run_invocation_id(run: Any) -> str | None:
    metadata = _value(run, "metadata")
    if not isinstance(metadata, Mapping):
        return None
    try:
        return resolve_invocation_id(metadata)
    except ValueError:
        return None


async def _thread_cost(thread_id: str, run: Any) -> dict[str, Any]:
    run_detail = _run_detail(run)
    if run_detail and run_detail.get("status") in {"pending", "running"}:
        return {"status": "pending", "total_usd": None}
    invocation_id = _run_invocation_id(run)
    if not invocation_id:
        return {"status": "unavailable", "total_usd": None}
    metadata = _value(run, "metadata")
    lookup_start = (
        metadata.get("invocation_started_at") if isinstance(metadata, Mapping) else None
    ) or _value(run, "created_at")
    try:
        snapshot = await get_langsmith_thread_cost(
            thread_id,
            invocation_id,
            lookup_start=str(lookup_start) if lookup_start else None,
        )
    except LangSmithCostUnavailable:
        return {"status": "unavailable", "total_usd": None}
    except Exception:
        logger.debug("Could not load thread cost for %s", thread_id, exc_info=True)
        return {"status": "unavailable", "total_usd": None}
    if snapshot is None:
        return {"status": "pending", "total_usd": None}
    return {
        "status": "available",
        "total_usd": snapshot.total_cost,
        "last_end_time": snapshot.last_end_time.isoformat(),
    }


async def _queued_message_count(thread_id: str) -> int:
    try:
        return len(await QueuedMessage.for_thread(thread_id))
    except Exception:
        logger.warning(
            "Could not count queued messages",
            exc_info=True,
            extra={"thread_id": thread_id},
        )
        return 0


def _compact_plan(content: Mapping[str, Any], comments: list[dict[str, Any]]) -> dict[str, Any]:
    approved_by = content.get("approved_by")
    html_content = content.get("html")
    markdown_content = content.get("markdown")
    if isinstance(html_content, str) and html_content:
        plan_format: PlanFormat | None = "html"
        plan_content: str | None = HtmlArtifact.compact_for_inspection(html_content)
    elif isinstance(markdown_content, str) and markdown_content:
        plan_format = "markdown"
        plan_content = markdown_content
    else:
        plan_format = None
        plan_content = None
    returned_comments = [
        {
            "id": comment.get("id"),
            "author": comment.get("author"),
            "author_login": comment.get("author_login"),
            "body": str(comment.get("body") or "")[:_MAX_DETAIL_MESSAGE_CHARS],
            "parent_id": comment.get("parent_id"),
            "anchor": comment.get("anchor") if isinstance(comment.get("anchor"), Mapping) else None,
            "created_at": comment.get("created_at"),
        }
        for comment in comments[:_MAX_PLAN_COMMENTS]
    ]
    return {
        "status": content.get("status"),
        "format": plan_format,
        "content": plan_content[:_MAX_INSPECTION_CONTENT_CHARS] if plan_content else None,
        "content_truncated": bool(
            plan_content and len(plan_content) > _MAX_INSPECTION_CONTENT_CHARS
        ),
        "comments": returned_comments,
        "comment_count": len(comments),
        "comments_truncated": len(returned_comments) < len(comments),
        "approved_by": dict(approved_by) if isinstance(approved_by, Mapping) else None,
        "approved_at": content.get("approved_at"),
    }


def _compact_approvals(approvals: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "fingerprint": item.get("fingerprint"),
            "status": item.get("status"),
            "repo": item.get("repo"),
            "branch": item.get("branch"),
            "file_count": len(item.get("files") or []),
            "approval_url": item.get("approvalUrl"),
            "requested_at": item.get("requestedAt"),
            "decided_at": item.get("decidedAt"),
            "decided_by": item.get("decidedBy"),
        }
        for item in workflow_push_approval_responses(approvals)
    ]


def _looks_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def _private_thread_context(actor: _Actor) -> bool:
    if actor.automation:
        return False
    if RunConfig.parse(_config().get("configurable")).mcp_caller:
        return True
    thread_id = as_json_object(_config().get("configurable")).get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        return False
    try:
        thread = await langgraph_client().threads.get(thread_id)
    except Exception:
        return False
    metadata = thread_metadata(thread)
    return metadata.get("visibility") == "private" and thread_is_owner(metadata, actor.login)


async def _linked_pr_items(
    owner: str, repo: str, number: int, actor: _Actor
) -> list[Mapping[str, object]]:
    """Listed threads the PR record links that ``actor`` may read, primary first."""
    pull_request = await PullRequest.load(owner, repo, number)
    ids = list(dict.fromkeys(await pull_request.linked_threads(backfill=False)))
    indexed = await THREADS.get_many(ids)
    ids = [
        thread_id
        for thread_id in ids
        if (thread := indexed.get(thread_id)) is not None
        and not thread_is_unlisted(thread.metadata)
        and thread_source(thread.metadata) in SURFACED_SOURCES
    ]
    items = []
    for start in range(0, len(ids), 8):
        results = await asyncio.gather(
            *(_authorized_locator(thread_id, actor) for thread_id in ids[start : start + 8]),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, HTTPException):
                logger.debug("Linked PR thread unavailable", exc_info=result)
                continue
            if isinstance(result, BaseException):
                raise result
            if not isinstance(result, dict):
                _, summary = result
                items.append(summary)
    return items


async def _authorized_locator(
    locator: str,
    actor: _Actor,
    *,
    admin_override: bool = False,
    action: ThreadAction | None = None,
    relayed_from: object = None,
) -> tuple[str, Mapping[str, Any]] | dict[str, Any]:
    langsmith_locator = parse_langsmith_locator(locator)
    slack_locator = parse_slack_thread_url(locator)
    thread_id = dashboard_thread_id(locator) or ""
    if langsmith_locator:
        thread_id = await get_open_swe_thread_id_from_langsmith(locator) or ""
        if not thread_id:
            return _failure("Could not resolve LangSmith trace to a Robin thread")
    elif slack_locator:
        thread_id = await lookup_slack_link_thread_id(locator) or ""
        if not thread_id:
            return _failure("Could not resolve Slack link to a Robin thread")
    if not thread_id:
        return _failure(
            "thread_id must be an exact thread ID, Robin dashboard URL, Slack link, "
            "or LangSmith trace URL"
        )
    try:
        summary = await get_dashboard_thread(
            thread_id,
            actor.login,
            email=actor.email,
        )
    except HTTPException as exc:
        if exc.status_code != 404 or langsmith_locator or not _looks_uuid(locator):
            raise
        resolved = await get_open_swe_thread_id_from_langsmith(locator)
        if not resolved or resolved == thread_id:
            raise
        thread_id = resolved
        summary = await get_dashboard_thread(
            thread_id,
            actor.login,
            email=actor.email,
        )
    if (
        summary.get("visibility") == "private"
        and not admin_override
        and not await _private_thread_context(actor)
    ):
        if not (
            action == "send_message"
            and thread_id == relayed_from
            and thread_is_owner({"owner_login": summary.get("ownerLogin")}, actor.login)
        ):
            return _failure(
                "this private thread can only be reached from its owner's private conversation",
                status_code=403,
            )
    return thread_id, summary


def _summary_matches_pr(summary: Mapping[str, Any], locator: str) -> bool:
    expected = parse_github_pr_url(locator)
    if expected is None:
        return False
    pr = summary.get("pr")
    pull_requests = summary.get("pullRequests")
    records = [pr] if isinstance(pr, Mapping) else []
    if isinstance(pull_requests, list):
        records.extend(record for record in pull_requests if isinstance(record, Mapping))
    for record in records:
        url = record.get("url")
        actual = parse_github_pr_url(url) if isinstance(url, str) else None
        if (
            actual is not None
            and actual.owner.lower() == expected.owner.lower()
            and actual.repo.lower() == expected.repo.lower()
            and actual.number == expected.number
        ):
            return True
    return False


def _available_actions(
    *,
    admin: bool,
    can_send: bool,
    running: bool,
    resolved: bool,
    can_delete_plan_comment: bool,
    plan: Mapping[str, Any],
    approvals: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    actions = ["send_message"] if can_send else []
    plan_status = plan.get("status")
    if plan_status:
        actions.append("add_plan_comment")
    if can_delete_plan_comment:
        actions.append("delete_plan_comment")
    actions.extend(["rename", "mark_read", "mark_unread"])
    actions.append("unresolve" if resolved else "resolve")
    if running:
        actions.append("cancel")
    if plan_status:
        actions.append("update_plan")
    if any(record.get("status") == WORKFLOW_APPROVAL_PENDING for record in approvals.values()):
        actions.append("share_workflow_approval")
    if admin and running:
        actions.append("admin_cancel")
    return actions


@expose_mcp()
async def get_thread(
    thread_id: str,
    state: ThreadState = None,
) -> dict[str, Any]:
    """Inspect a thread, including last_assistant_message (text tail, truncated, timestamp) or None."""
    actor = await _reader(state)
    if actor is None:
        return _failure(_NO_READER)
    locator = thread_id.strip()
    try:
        resolved = await _authorized_locator(locator, actor)
        if isinstance(resolved, dict):
            return resolved
        thread_id, summary = resolved
        client = langgraph_client()
        async with asyncio.TaskGroup() as tasks:
            thread_task = tasks.create_task(THREADS.get(thread_id))
            state_task = tasks.create_task(client.threads.get_state(thread_id))
            runs_task = tasks.create_task(client.runs.list(thread_id, limit=_MAX_RUNS + 1))
            plan_content_task = tasks.create_task(get_plan_content(thread_id))
            plan_comments_task = tasks.create_task(list_plan_comments(thread_id))
            approvals_task = tasks.create_task(get_workflow_push_approvals(thread_id))
            queued_count_task = tasks.create_task(_queued_message_count(thread_id))
            # Fetched separately from `runs_task` (bounded to the recent-history
            # window): a pending run enqueued long ago can fall outside that
            # window while a busy thread accumulates newer completed runs.
            pending_runs_task = tasks.create_task(
                client.runs.list(thread_id, status="pending", limit=1000)
            )
            runs = await runs_task
            cost_task = tasks.create_task(_thread_cost(thread_id, runs[0] if runs else None))
        thread = thread_task.result()
        if thread is None:
            raise HTTPException(404, "thread not found")
        can_send = not actor.automation and thread.runtime == "mda"
        if can_send:
            try:
                await assert_thread_postable(thread.metadata, actor.login, actor.email)
            except HTTPException as exc:
                logger.debug("Thread does not accept messages: %s", exc.detail)
                can_send = False
        thread_state = state_task.result()
        cost = cost_task.result()
        plan_content = plan_content_task.result()
        plan_comments = plan_comments_task.result()
        approvals = approvals_task.result()
        queued_count = queued_count_task.result()
        # `queued_count` only sees the in-run injection queue (Slack context,
        # steered follow-ups). A composer follow-up
        # enqueued via the server-backed queue adapter is a genuine
        # LangGraph run instead — count it too.
        queued_count += len(pending_runs_task.result())
    except HTTPException as exc:
        if exc.status_code == 404:
            return _failure(
                "thread not found or inaccessible; the ID may be wrong, or the thread "
                "may be private or otherwise unavailable to you",
                status_code=404,
            )
        return _http_failure(exc)
    except Exception:
        logger.exception("Could not load thread %s", thread_id)
        return _failure("Could not load thread")

    metadata = thread.metadata
    latest_run = runs[0] if runs else None
    plan = _compact_plan(plan_content or {}, plan_comments)
    running = summary.get("status") == "running"
    can_delete_plan_comment = any(
        comment.get("author_login") == actor.login for comment in plan_comments
    )
    pr = summary.get("pr")
    pr_url = pr.get("url") if isinstance(pr, Mapping) else None
    links = {
        "web": dashboard_thread_url(thread_id),
        "plan": dashboard_plan_url(thread_id) if plan.get("status") else None,
        "trace": summary.get("traceUrl"),
        "source": summary.get("sourceUrl"),
        "pull_request": pr_url,
    }
    logins = participant_logins(metadata.get(PARTICIPANT_LOGINS_KEY))
    returned_participants = logins[:100]
    slack_locator = parse_slack_thread_url(locator)
    return {
        "success": True,
        "thread": _list_item(summary, locator=locator),
        "participant_logins": returned_participants,
        "participant_count": len(logins),
        "participants_truncated": len(returned_participants) < len(logins),
        "latest_run": _run_detail(latest_run),
        "recent_runs": _run_history(runs),
        "last_user_message": _last_user_message(thread_state),
        "last_assistant_message": _last_assistant_message(thread_state),
        "transcript": _transcript(thread_state),
        "state": _state_summary(thread_state),
        "queued_message_count": queued_count,
        "cost": cost,
        "plan": plan,
        "workflow_approvals": _compact_approvals(approvals),
        "links": links,
        "langsmith": _langsmith_identifiers(summary.get("traceUrl"), locator),
        "slack": slack_locator and _slack_identifiers(locator),
        "available_actions": []
        if actor.automation
        else _available_actions(
            admin=actor.admin,
            can_send=can_send,
            running=running,
            resolved=summary.get("resolved") is True,
            can_delete_plan_comment=can_delete_plan_comment,
            plan=plan,
            approvals=approvals,
        ),
    }


def _message_args(
    message: str, model_id: str | None, effort: str | None
) -> dict[str, Any] | tuple[str | None, str | None]:
    """Validate send_message arguments before any thread access."""
    if not message.strip():
        return _failure("message is required for send_message")
    if len(message) > _MAX_MESSAGE_CHARS:
        return _failure(f"message must be at most {_MAX_MESSAGE_CHARS} characters")
    if bool(model_id) != bool(effort):
        return _failure("model_id and effort must be provided together")
    if model_id and effort:
        if model_id in SUPPORTED_MODEL_IDS and model_supports_effort(model_id, effort):
            return model_id, effort
        return _failure("model_id and effort are not a supported combination")
    return model_id, effort


async def _send_message(
    thread_id: str,
    actor: _Actor,
    message: str,
    *,
    model_id: str | None,
    effort: str | None,
    expect_result: bool,
) -> dict[str, Any]:
    # The dashboard's own send: a busy thread gets the message as a follow-up run queued
    # behind the live one, which the live run may take into its conversation.
    # Marked as relayed so it never moves the recipient's conversation to Web.
    configurable: dict[str, Any] = {}
    params: dict[str, Any] = {
        "input": {"messages": [{"type": "human", "content": message}]},
        "config": {"configurable": configurable},
    }
    if model_id and effort:
        configurable.update(agent_model_id=model_id, agent_effort=effort)
        # A run that took it would answer on its own model: it waits for a run of its own.
        params["multitask_strategy"] = "enqueue"
    command = {"id": 1, "method": "run.start", "params": params}
    caller = RunConfig.from_config(_config())
    caller_thread_id = caller.thread_id
    status_code, content, _ = await proxy_dashboard_thread_commands(
        thread_id,
        actor.login,
        json.dumps(command).encode(),
        email=actor.email,
        relayed_from=caller_thread_id,
        relayed_origin=RunOrigin.resolve(caller.origin, fallback=caller.source),
    )
    try:
        reply = _CommandReply.model_validate_json(content or b"{}")
    except ValidationError:
        reply = _CommandReply()
    if status_code not in {200, 202, 204}:
        return _failure(reply.detail or "Could not start thread run", status_code=status_code)
    if reply.type == "error":
        return _failure(reply.message or "Could not start thread run")
    result = reply.result
    mode = "steered" if result.steered else "queued" if result.queued else "started"
    if isinstance(caller_thread_id, str) and caller_thread_id != thread_id:
        from openswe.slack.routed_work import RoutedWork

        try:
            # A steerable message reports when its queued run ends. If the live run takes
            # it instead, the queued run reports nothing, and the live run can't yet be
            # tied to the message.
            await RoutedWork(caller_thread_id).hand_off(
                thread_id, result.run_id if expect_result else None
            )
        except Exception:
            logger.exception(
                "Could not track routed thread progress",
                extra={"origin_thread_id": caller_thread_id, "destination_thread_id": thread_id},
            )
    sent: dict[str, Any] = {
        "success": True,
        "mode": mode,
        "run_id": result.run_id,
        "recipient_thread_id": thread_id,
        "web_url": dashboard_thread_url(thread_id),
    }
    if result.steered and expect_result:
        sent["note"] = _STEERED_NOTE
    return sent


_STEERED_NOTE = (
    "The thread is busy and may take this message into its current run. If it does, "
    "no result comes back here: check with get_thread before telling the person it is done."
)


class _CommandResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run_id: str | None = None
    queued: bool = False
    steered: bool = False


class _CommandReply(BaseModel):
    """The commands proxy's reply to ``run.start``: a start, a steer, or a queued follow-up."""

    model_config = ConfigDict(extra="ignore")

    result: _CommandResult = Field(default_factory=_CommandResult)
    detail: str | None = None
    type: str | None = None
    message: str | None = None


def _required(value: str | None, name: str, action: str) -> dict[str, Any] | None:
    if isinstance(value, str) and value.strip():
        return None
    return _failure(f"{name} is required for {action}")


def _unexpected_action_arguments(
    action: str,
    *,
    message: str | None,
    title: str | None,
    comment: str | None,
    comment_id: str | None,
    content: str | None,
    content_format: PlanFormat,
    fingerprint: str | None,
    model_id: str | None,
    effort: str | None,
) -> list[str]:
    allowed = {
        "send_message": {"message", "model_id", "effort"},
        "rename": {"title"},
        "cancel": set(),
        "admin_cancel": set(),
        "resolve": set(),
        "unresolve": set(),
        "mark_read": set(),
        "mark_unread": set(),
        "add_plan_comment": {"comment"},
        "delete_plan_comment": {"comment_id"},
        "update_plan": {"content", "content_format"},
        "share_workflow_approval": {"fingerprint"},
    }.get(action, set())
    provided = {
        key
        for key, value in {
            "message": message,
            "title": title,
            "comment": comment,
            "comment_id": comment_id,
            "content": content,
            "fingerprint": fingerprint,
            "model_id": model_id,
            "effort": effort,
        }.items()
        if isinstance(value, str) and value.strip()
    }
    if content_format != "html":
        provided.add("content_format")
    return sorted(provided - allowed)


@expose_mcp()
@audit_tool()
async def reorder_sidebar_threads(
    thread_ids: list[str],
    project: str | None = None,
    repo: str | None = None,
    ownerless: bool = False,
    state: ThreadState = None,
) -> dict[str, object]:
    """Reorder the requester's threads within one personal sidebar folder."""
    actor = await _actor(state)
    if actor is None:
        return {"ok": False, "error": _NO_WRITER}
    try:
        body = SidebarThreadOrderBody(
            thread_ids=thread_ids, project=project, repo=repo, ownerless=ownerless
        )
        await SIDEBAR_ORDERS.reorder(actor.login, body, email=actor.email)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


@expose_mcp()
@audit_tool()
async def reorder_thread_pins(
    thread_ids: list[str],
    state: ThreadState = None,
) -> dict[str, object]:
    """Reorder the verified requester's already pinned sidebar threads."""
    actor = await _actor(state)
    if actor is None:
        return {"ok": False, "error": _NO_WRITER}
    try:
        await THREAD_PINS.reorder(actor.login, thread_ids)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


@expose_mcp()
@audit_tool()
async def manage_thread(
    thread_id: str,
    action: ThreadAction,
    message: str | None = None,
    comment: str | None = None,
    comment_id: str | None = None,
    content: str | None = None,
    content_format: PlanFormat = "html",
    fingerprint: str | None = None,
    model_id: str | None = None,
    effort: str | None = None,
    title: str | None = None,
    expect_result: bool = True,
    state: ThreadState = None,
) -> dict[str, Any]:
    """Implement the `manage_thread` tool."""
    actor = await _actor(state)
    if actor is None:
        return _failure(_NO_WRITER)
    thread_id = thread_id.strip()
    if not thread_id:
        return _failure("thread_id is required")
    unexpected = _unexpected_action_arguments(
        action,
        message=message,
        title=title,
        comment=comment,
        comment_id=comment_id,
        content=content,
        content_format=content_format,
        fingerprint=fingerprint,
        model_id=model_id,
        effort=effort,
    )
    if unexpected:
        return _failure(f"Unexpected arguments for {action}: {', '.join(unexpected)}")
    if action != "send_message" and not expect_result:
        return _failure("expect_result is only supported for send_message")
    if action == "admin_cancel" and not actor.admin:
        return _failure("Only workspace admins can cancel another user's thread")
    if action == "send_message":
        validated = _message_args(message or "", model_id, effort)
        if isinstance(validated, dict):
            return validated
        model_id, effort = validated

    try:
        admin_override = action == "admin_cancel" and actor.admin
        configurable = as_json_object(_config().get("configurable"))
        relayed_from = configurable.get(RELAYED_FROM_KEY)
        # The newest message a person wrote says whether the turn was relayed: a run may
        # have taken it in after it started (MDA's steering), with its run config left behind.
        messages = state.get("messages") if state else None
        if isinstance(messages, list) and (asker := Provenance.latest_human(messages)):
            relayed_from = asker.relayed_from
        resolved = await _authorized_locator(
            thread_id,
            actor,
            admin_override=admin_override,
            action=action,
            relayed_from=relayed_from,
        )
        if isinstance(resolved, dict):
            return resolved
        thread_id, summary = resolved
        if action == "send_message":
            return await _send_message(
                thread_id,
                actor,
                message or "",
                model_id=model_id,
                effort=effort,
                expect_result=expect_result,
            )
        if action == "rename":
            try:
                body = thread_routes.ThreadRenameBody(title=title or "")
            except ValidationError:
                return _failure(f"title must be between 1 and {_MAX_TITLE_CHARS} characters")
            thread = await thread_routes.api_rename_thread(thread_id, body, session=actor.session)
            return {"success": True, "thread": _list_item(thread)}
        if action == "cancel":
            thread = await cancel_dashboard_thread(thread_id, actor.login, email=actor.email)
            return {"success": True, "thread": _list_item(thread)}
        if action == "admin_cancel":
            thread = await admin_cancel_dashboard_thread(thread_id, actor.login, email=actor.email)
            if summary.get("visibility") == "private":
                return {
                    "success": True,
                    "thread": {"id": thread_id, "status": thread.get("status")},
                }
            return {"success": True, "thread": _list_item(thread)}
        if action in {"mark_read", "mark_unread"}:
            result = await thread_routes.api_set_thread_read_state(
                thread_id,
                thread_routes.ThreadReadState(viewed=action == "mark_read"),
                session=actor.session,
            )
            return {"success": True, "thread_id": thread_id, "viewed": result.viewed}
        if action in {"resolve", "unresolve"}:
            thread = await resolve_dashboard_thread(
                thread_id,
                actor.login,
                resolved=action == "resolve",
                email=actor.email,
            )
            return {"success": True, "thread": _list_item(thread)}
        if action == "add_plan_comment":
            if error := _required(comment, "comment", action):
                return error
            if len(comment or "") > _MAX_COMMENT_CHARS:
                return _failure(f"comment must be at most {_MAX_COMMENT_CHARS} characters")
            result = await plan_api.post_plan_comment(
                thread_id,
                plan_api.CommentBody(body=comment or ""),
                session=actor.session,
            )
            return {"success": True, "comment": result}
        if action == "delete_plan_comment":
            if error := _required(comment_id, "comment_id", action):
                return error
            result = await plan_api.remove_plan_comment(
                thread_id,
                comment_id or "",
                session=actor.session,
            )
            return {"success": True, **result}
        if action == "update_plan":
            if error := _required(content, "content", action):
                return error
            if len(content or "") > _MAX_PLAN_CHARS:
                return _failure(f"content must be at most {_MAX_PLAN_CHARS} characters")
            existing = await get_plan_content(thread_id, raise_on_error=True) or {}
            existing_format = (
                "markdown"
                if isinstance(existing.get("markdown"), str) and not existing.get("html")
                else "html"
            )
            if content_format != existing_format:
                return _failure(f"existing plan format is {existing_format}")
            update = plan_api.PlanUpdate(**{content_format: content})
            result = await plan_api.update_plan(thread_id, update, session=actor.session)
            return {
                "success": True,
                "status": result.get("status"),
                "format": content_format,
                "content_length": len(content or ""),
                "plan_url": dashboard_plan_url(thread_id),
            }
        if action == "share_workflow_approval":
            if error := _required(fingerprint, "fingerprint", action):
                return error
            current_thread_id = RunConfig.parse(_config().get("configurable")).thread_id
            if not current_thread_id:
                return _failure("A current thread is required to share a workflow approval")
            result = await share_workflow_approval(
                thread_id,
                fingerprint or "",
                current_thread_id=current_thread_id,
                actor_login=actor.login,
            )
            return {"success": True, **result}
        return _failure(f"unsupported action: {action}")
    except HTTPException as exc:
        return _http_failure(exc)
    except Exception:
        logger.exception("Thread action %s failed for %s", action, thread_id)
        return _failure("Thread action failed")


@expose_mcp()
@audit_tool()
async def start_thread(
    title: str,
    instructions: str,
    repos: list[str] | None = None,
    visibility: Literal["workspace", "private"] = "workspace",
    model_id: str | None = None,
    effort: str | None = None,
    state: ThreadState = None,
) -> dict[str, Any]:
    """Implement the `start_thread` tool."""
    from openswe.tasks.service import model_choice

    actor = await _actor(state)
    if actor is None:
        return _failure(_NO_WRITER)
    title = title.strip()
    instructions = instructions.strip()
    if not title:
        return _failure("title is required")
    if not instructions:
        return _failure("instructions is required")
    if len(instructions) > _MAX_MESSAGE_CHARS:
        return _failure(f"instructions must be at most {_MAX_MESSAGE_CHARS} characters")
    clean_repos = list(dict.fromkeys(repo.strip() for repo in repos or () if repo.strip()))
    if model_id and not effort:
        # A named model runs at its own default effort, even the workspace default model.
        effort = next((m["default_effort"] for m in SUPPORTED_MODELS if m["id"] == model_id), None)
    try:
        # Checked as a worker's pick is, but with no thread to inherit from.
        picked = await model_choice({}, model_id, effort) if model_id or effort else None
    except ValueError as exc:
        return _failure(str(exc))
    try:
        thread_id = await start_dashboard_thread(
            actor.login,
            actor.email,
            title=title[:_MAX_TITLE_CHARS],
            prompt=prompt(
                "runs/started-thread", instructions=instructions, other_repos=clean_repos[1:]
            ),
            repos=clean_repos,
            visibility="private" if visibility == "private" else "public",
            handed_off_from=RunConfig.from_config(_config()).thread_id,
            model_choice=picked,
            use_personal_model=True,
        )
    except HTTPException as exc:
        return _http_failure(exc)
    except Exception:
        logger.exception("Starting a thread failed", extra={"repos": clean_repos})
        return _failure("Thread start failed")
    return {
        "success": True,
        "thread_id": thread_id,
        "dashboard_url": dashboard_thread_url(thread_id),
    }
