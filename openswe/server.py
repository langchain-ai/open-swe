"""What starting an Open SWE agent run works out, and what preparing its turns does.

Resolves the run's models, builds the curated tool list plus optional integrations,
and sets the rules MDA's middleware follows around each model call (``agent_catalog``).
All per-thread state lives in the sandbox + thread metadata; the agent itself is
stateless.
"""

# ruff: noqa: E402, PLC2701
import logging
import time
import warnings
from collections.abc import Awaitable, Mapping, Sequence
from functools import cache, cached_property
from typing import Any, Final, Literal
from uuid import UUID

from runtime_api.provenance import Provenance

from openswe.config import ENV
from openswe.execution import ExecutionProfile

logger = logging.getLogger(__name__)

from langgraph.graph.state import RunnableConfig
from langgraph.runtime import Runtime
from langgraph_sdk import get_client
from runtime_api import sandbox_setup
from runtime_api.catalog import (
    SEARCH_TOOLS,
    InboxSpec,
    LoopRules,
    ModelExperiment,
    ReplyRules,
    RoutingRules,
)
from runtime_api.endpoint import QUICK_CALL_SECONDS
from runtime_api.gateway_auth import GatewayBearer
from runtime_api.loop import MODEL_SELECTION_KEY, RunSender, RunStarted

warnings.filterwarnings("ignore", module="langchain_core._api.deprecation")

import asyncio
from dataclasses import replace

# Suppress Pydantic v1 compatibility warnings from langchain on Python 3.14+
warnings.filterwarnings("ignore", message=".*Pydantic V1.*", category=UserWarning)

from deepagents.backends.protocol import SandboxBackendProtocol
from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool
from langchain_core.tools import tool as as_tool
from langchain_quickjs._ptc import is_valid_ptc_tool_name, to_camel_case
from langsmith.sandbox import SandboxRetryableConnectionError
from pydantic import JsonValue, TypeAdapter
from runtime_api.model_catalog import DISABLED_MODEL_IDS, INACTIVE_DEFAULT_MODEL_IDS, NEON_MODEL_ID
from runtime_api.models import DEFAULT_LLM_MAX_TOKENS, make_model, provider_model_kwargs

from openswe.agent_api.tokens import AGENT_TURN_KEY, AgentTurnSettings
from openswe.analytics.usage import record_agent_invocation_usage
from openswe.bridge.local_access import (
    local_execute,
    local_export_file,
    local_import_file,
    local_ls,
    local_read_file,
    local_write_file,
)
from openswe.client_tools import CLIENT_OWNED_SERVER_TOOLS
from openswe.credential_scope import private_credential_login
from openswe.dashboard.agent_overrides import (
    load_profile,
    profile_draft_prs,
    resolve_github_login,
)
from openswe.dashboard.langsmith_oauth import LangSmithModelAccess
from openswe.dashboard.options import (
    SUPPORTED_MODEL_IDS,
    available_requested_models,
    default_vision_model_pair,
    gate_fable_model,
    model_supports_effort,
    model_supports_images,
)
from openswe.dashboard.profiles import PROFILES
from openswe.dashboard.settings import Settings, fallback_settings, get_settings
from openswe.dashboard.settings_cache import cached_settings
from openswe.github.token import resolve_github_token
from openswe.input_messages import (
    dynamic_context_hash,
    person_introduction,
    visible_dynamic_context_hashes,
)
from openswe.mcp import load_mcp_tools
from openswe.mcp.managed import (
    BotTools,
    PersonalTools,
    managed_tools_configured,
)
from openswe.mcp.runtime import MCPTools, catalog_note
from openswe.middleware import (
    BasePrepareRunMiddleware,
    DynamicToolMiddleware,
)
from openswe.middleware.model_selection import RoutingMode
from openswe.middleware.plugin_chat import PluginChatTools
from openswe.middleware.prepare_run import PrepareRunState
from openswe.middleware.require_user_reply import (
    CARD_TOOLS,
    REPLY_GUARD,
    SLACK_REPLY_SURFACE,
    WAKEUP_TOOLS,
    WEB_REPLY_SURFACE,
    ReplySurface,
    reply_nudge,
)
from openswe.middleware.sandbox_circuit_breaker import post_sandbox_unreachable_notification
from openswe.middleware.stale_execution import StaleExecutionReporter
from openswe.middleware.task_coordination import TaskCoordinationMiddleware
from openswe.model_request import (
    ModelSelectionDecision,
    infer_requested_model,
    model_selection_trace,
)
from openswe.model_routing import ModelTier, RoutingArm
from openswe.prompt import SystemPrompt, TurnContext, construct_system_prompt
from openswe.prompts import apply_tool_descriptions, prompt, warm_tool_schemas
from openswe.routing.tools import (
    bind_repository,
    bind_slack_channel,
    bind_slack_channel_prefix,
    list_integration_bindings,
    unbind_repository,
    unbind_slack_channel,
    unbind_slack_channel_prefix,
)
from openswe.run_config import RunConfig
from openswe.runtime.constants import (
    DEFAULT_LLM_MODEL_ID as DEFAULT_LLM_MODEL_ID,
)
from openswe.runtime.constants import MODEL_CALL_RECURSION_LIMIT
from openswe.sandboxes.errors import SandboxHandedOverError, SandboxUnreachableError
from openswe.sandboxes.lifecycle import (
    take_stale_boot,
)
from openswe.sandboxes.paths import resolve_sandbox_work_dir
from openswe.sandboxes.personal_access import personal_thread
from openswe.sandboxes.providers.langsmith import TimeoutLangSmithSandbox, service_identity_jwks_url
from openswe.sandboxes.retry import SANDBOX_ATTACH_MAX_ELAPSED, retry_transient_sandbox_errors
from openswe.sandboxes.state import get_or_create_sandbox_backend_proxy, get_sandbox_metadata
from openswe.sandboxes.this_mac import MOVED_OFF_MAC_KEY
from openswe.sandboxes.thread_sandbox import SANDBOX_REPLACED_KEY
from openswe.sandboxes.tool_runtime import (
    FILESYSTEM_TOOL_NAMES,
    ModelChoice,
    SurfaceModels,
    SurfaceSubagent,
    ToolSurface,
)
from openswe.schedules.policy import AutomationPolicy
from openswe.search_policy import SHELL_SEARCH_EXCLUDED_TOOLS
from openswe.slack.client import get_slack_user_timezone, remember_slack_user_timezone
from openswe.slack.dm import is_concierge_thread, is_dm_channel
from openswe.slack.staged_files import slack_files_pending, upload_files
from openswe.tasks.schemas import (
    WORKER_AUTO_OVERRIDDEN_KEY,
    WORKER_INHERITS_AUTO_KEY,
    ThreadMetadata,
)
from openswe.tasks.store import Task
from openswe.thread_title import (
    ANTHROPIC_TITLE_GENERATION_MAX_TOKENS,
    TITLE_GENERATION_MAX_TOKENS,
    TITLE_REQUEST_MAX_RETRIES,
    TITLE_REQUEST_TIMEOUT_SECONDS,
    schedule_thread_title_generation,
)
from openswe.threads.recent_context import RecentContextAudience, recent_thread_context_section
from openswe.threads.store import THREADS
from openswe.threads.summary import DASHBOARD_SOURCE
from openswe.tools import (
    accept_proactive_offer,
    add_managed_tools_server,
    assign_human_reviewer,
    auto_assign_human_reviewer,
    background_execute,
    background_task,
    connect_managed_tools,
    create_automation,
    create_project,
    create_sandbox_file_download_url,
    delete_automation,
    delete_organization_skill,
    delete_user_skill,
    discover_managed_tools,
    dismiss_human_review_request,
    execute_database_sql,
    expedite_pr_approval,
    expose_port,
    fetch_url,
    get_human_review_status,
    get_thread,
    http_request,
    link_pull_request,
    list_automations,
    list_event_types,
    list_projects,
    list_threads,
    listen_events,
    manage_baby_sit,
    manage_thread,
    merge_expedited_pr,
    monitor,
    move_thread_to_project,
    open_pull_request,
    output_iframe,
    patch_settings,
    plan_walkthrough,
    preview_app,
    publish_app,
    publish_artifact,
    read_only_sql,
    read_settings,
    read_usage,
    read_user_settings,
    recheck_pr_approval,
    record_proactive_offer,
    reorder_sidebar_threads,
    reorder_thread_pins,
    request_human_review,
    request_pr_review,
    request_rollout_check,
    request_terminal_command,
    save_organization_skill,
    save_user_instructions,
    save_user_settings,
    save_user_skill,
    schedule_thread_wakeup,
    search_pull_requests,
    send_announcement,
    share_project,
    slack_add_reaction,
    slack_attach_html,
    slack_breakout_thread,
    slack_list_channel_members,
    slack_list_channels,
    slack_move_thread,
    slack_no_reply_needed,
    slack_offer_thread_reply,
    slack_post_message,
    slack_read_channel_messages,
    slack_read_thread_messages,
    slack_reply,
    slack_search,
    slack_search_channel_directory,
    snapshotctl,
    start_thread,
    submit_thread_feedback,
    switch_to_performance_model,
    transcribe_audio,
    trigger_automation,
    unshare_project,
    update_automation,
    update_project,
    upload_session,
    write_database_rows,
)
from openswe.tools.access import permitted, resolve_access
from openswe.tools.add_review_comment import add_review_comment
from openswe.tools.admin_gate import (
    actor_has_admin_context,
    participant_is_admin,
)
from openswe.tools.manage_model_defaults import manage_model_defaults
from openswe.tools.manage_review_apps import manage_review_apps
from openswe.tools.merge_queue import (
    merge_queue_advisory_notify,
    merge_queue_advisory_quarantine,
    merge_queue_advisory_report,
    merge_queue_advisory_status,
    merge_queue_cancel_validation,
    merge_queue_dequeue,
    merge_queue_escalate_watchdog,
    merge_queue_follow_up,
    merge_queue_notify,
    merge_queue_quarantine_test,
    merge_queue_recover,
    merge_queue_recovery_status,
    merge_queue_repair_progress,
    merge_queue_resume,
)
from openswe.tools.page_commands import PageTools
from openswe.tools.propose_pr_review import propose_pr_review
from openswe.tools.propose_review_comment import propose_review_comment
from openswe.tools.record_dictation_transcript import record_dictation_transcript
from openswe.tools.slack_bots import allow_slack_bot, list_slack_bots, remove_slack_bot
from openswe.tools.snapshotctl import (
    publish_execution_image,
    read_execution_image,
    rebuild_execution_image,
)
from openswe.tools.submit_review_assessment_feedback import submit_review_assessment_feedback
from openswe.tools.task_threads import (
    control_worker,
    message_task_thread,
    task_status,
)
from openswe.tools.upgrade_app_installs import upgrade_app_installs
from openswe.trace_metadata import RunOrigin
from openswe.users import User
from openswe.utils import ttl_cache
from openswe.utils.authorship import (
    OPEN_SWE_BOT_EMAIL,
    OPEN_SWE_BOT_NAME,
    CollaboratorIdentity,
    ThreadParticipant,
    resolve_participant_identities,
    resolve_triggering_user_identity,
)
from openswe.utils.dashboard_handoff import RELAYED_FROM_KEY
from openswe.utils.dashboard_links import DashboardLinks, dashboard_plan_url
from openswe.utils.deferred_model import make_deferred_error_model
from openswe.utils.json_types import JsonObject, as_json_object, thread_metadata
from openswe.utils.startup_trace import aphase
from openswe.utils.thread_participants import PARTICIPANT_LOGINS_KEY, participant_logins
from openswe.utils.thread_reads import read_thread
from openswe.utils.thread_settings import (
    THREAD_SETTINGS_KEY,
    ThreadSettings,
    load_thread_settings,
    normalize_thread_settings,
    store_thread_settings,
)
from openswe.utils.tracing import run_tracing

client = get_client()

DEEP_AGENT_TOOL_NAMES = {
    "delete",
    "edit_file",
    "execute",
    "glob",
    "grep",
    "ls",
    "read_file",
    "task",
    "write_file",
}
DEEP_AGENT_EXCLUDED_TOOLS = SHELL_SEARCH_EXCLUDED_TOOLS
# A `/oswe` request has a channel but no Slack thread, so only the tools that act
# on one are out of reach. Everything else, writes included, stays available.
SLACK_ASK_EXCLUDED_TOOLS = DEEP_AGENT_EXCLUDED_TOOLS | frozenset(
    {
        "slack_add_reaction",
        "slack_attach_html",
        "slack_offer_thread_reply",
        "slack_move_thread",
    }
)
SLACK_BY_THE_WAY_EXCLUDED_TOOLS = SLACK_ASK_EXCLUDED_TOOLS | frozenset({"slack_breakout_thread"})


def _slack_ask_excluded_tools(cfg: RunConfig) -> frozenset[str]:
    if cfg.slack_by_the_way_thread_ts:
        return SLACK_BY_THE_WAY_EXCLUDED_TOOLS
    return SLACK_ASK_EXCLUDED_TOOLS


# Channel history also serves source-free requests; its own policy gates access.
SOURCE_FREE_SLACK_TOOLS: frozenset[str] = frozenset(
    {"slack_read_channel_messages", "slack_read_thread_messages"}
)


def _tool_description_values() -> dict[str, dict[str, object]]:
    return {"expose_port": {"jwks_url": service_identity_jwks_url(), "port": "<port>"}}


def warm_agent_build() -> None:
    """Pay a worker's one-time graph-building costs at startup instead of on its first run.

    That is every exported tool's schemas, and the tools MDA's tool calls are answered
    with, which take about a second of the loop to build.
    """
    import openswe.tools as tools

    functions = [getattr(tools, name) for name in tools.__all__]
    warm_tool_schemas(functions, _tool_description_values())
    agent_tools_by_name()


def _registered_tool_name(value: Any) -> str:
    name = getattr(value, "name", None) or getattr(value, "__name__", None)
    if not isinstance(name, str) or not name:
        raise TypeError(f"tool has no registered name: {value!r}")
    return name


async def _resolve_prompt_default_repo(cfg: RunConfig) -> dict[str, str] | None:
    if cfg.repo:
        return {"owner": cfg.repo.owner, "name": cfg.repo.name}

    if cfg.repo_explicitly_none is True:
        return None

    try:
        email = cfg.user_email or (
            cfg.slack_thread.triggering_user_email if cfg.slack_thread else None
        )
        user = (
            await User.for_login("github", cfg.github_login)
            if cfg.github_login
            else await User.for_email(email)
            if email
            else None
        )
        personal = await user.default_repo() if user else None
        return personal or (await get_settings()).default_repo
    except Exception:
        logger.debug("Failed to load the Robin default repo for prompt", exc_info=True)
        return None


async def _resolve_repo_custom_instructions(
    default_repo: dict[str, str] | None,
) -> str | None:
    """Load per-repo custom agent instructions for the resolved default repo."""
    if not default_repo or not default_repo.get("owner") or not default_repo.get("name"):
        return None
    try:
        from openswe.dashboard.agent_instructions import get_repo_agent_instructions

        return await get_repo_agent_instructions(default_repo["owner"], default_repo["name"])
    except Exception:
        logger.debug("Failed to load repo custom agent instructions", exc_info=True)
        return None


async def _thread_participant_identities(thread_id: str) -> list[CollaboratorIdentity]:
    """Git identities of everyone who has posted in this thread."""
    try:
        thread = await read_thread(thread_id)
        logins = participant_logins(thread_metadata(thread).get(PARTICIPANT_LOGINS_KEY))
        return await resolve_participant_identities(
            login for login in logins if not login.startswith("user:")
        )
    except Exception:
        logger.debug("Failed to resolve participant identities for %s", thread_id, exc_info=True)
        return []


async def _participant_user(login: str, person_id: str | None) -> User | None:
    """Resolve a participant by their canonical id before falling back to a surface login."""
    try:
        if person_id and person_id.startswith("user:"):
            user = await User.get(UUID(person_id.removeprefix("user:")))
            if user is not None:
                return user
        return await User.for_login("github", login) if login else None
    except Exception:
        logger.warning(
            "Could not resolve a participant; describing them from surface data",
            extra={"participant_login": login, "person_id": person_id},
            exc_info=True,
        )
        return None


async def _thread_participant(
    identity: CollaboratorIdentity,
    config: RunnableConfig,
    *,
    person_id: str | None = None,
    timezone: str = "",
    slack_user_id: str = "",
) -> ThreadParticipant:
    user = await _participant_user(identity.github_login, person_id)
    login = (user.github_login if user else "") or identity.github_login
    slack_user_id = slack_user_id or (user.slack_user_id if user else "")
    if timezone and slack_user_id:
        remember_slack_user_timezone(slack_user_id, timezone)
    elif slack_user_id:
        timezone = await get_slack_user_timezone(slack_user_id)
    if not login:
        profile, instructions = (
            await asyncio.gather(
                load_profile(f"user:{user.id}"),
                _resolve_user_custom_instructions(f"user:{user.id}"),
            )
            if user
            else (None, None)
        )
        return ThreadParticipant(
            identity=replace(
                identity,
                display_name=user.display_name or identity.display_name,
                commit_name="",
                commit_email="",
            )
            if user
            else identity,
            person_id=person_id or "",
            progress_updates=user.typed_preferences.progress_updates if user else "quiet",
            instructions=instructions or "",
            email=user.email if user else "",
            timezone=timezone,
            linked=user is not None,
            draft_prs=profile_draft_prs(profile),
            slack_user_id=slack_user_id,
        )
    identity = replace(identity, github_login=login)
    profile, workspace_admin, instructions = await asyncio.gather(
        load_profile(login),
        participant_is_admin(login),
        _resolve_user_custom_instructions(login),
    )
    display_name = (user.display_name if user else "") or identity.display_name or login
    return ThreadParticipant(
        identity=replace(
            identity,
            display_name=display_name,
            commit_name=display_name,
            commit_email=identity.login_noreply_email,
        ),
        person_id=person_id or (f"user:{user.id}" if user else f"github:{login}"),
        workspace_admin=workspace_admin,
        draft_prs=profile_draft_prs(profile),
        progress_updates=user.typed_preferences.progress_updates if user else "quiet",
        instructions=instructions or "",
        email=(user.email if user else "") or "",
        timezone=timezone,
        linked=user is not None,
        slack_user_id=slack_user_id,
    )


async def _thread_participants(
    thread_id: str,
    config: RunnableConfig,
    sender: CollaboratorIdentity | None,
    *,
    sender_person_id: str,
    sender_display_name: str = "",
    sender_timezone: str = "",
    sender_slack_user_id: str = "",
) -> list[ThreadParticipant]:
    """Everyone in the thread, each with the settings the agent acts under for them.

    The sender is keyed by the id their message envelope carries, so the turn's
    envelope resolves to their block even when no person row exists. Without a
    GitHub account they have no commit identity, and the surface's name for them
    is all anyone knows.
    """
    identities = await _thread_participant_identities(thread_id)
    resolved_sender = sender or (
        CollaboratorIdentity(display_name=sender_display_name, commit_name="", commit_email="")
        if sender_display_name
        else CollaboratorIdentity(
            display_name=OPEN_SWE_BOT_NAME,
            commit_name=OPEN_SWE_BOT_NAME,
            commit_email=OPEN_SWE_BOT_EMAIL,
        )
    )
    others = [
        identity
        for identity in identities
        if identity.github_login.casefold() != resolved_sender.github_login.casefold()
    ]
    return list(
        await asyncio.gather(
            _thread_participant(
                resolved_sender,
                config,
                person_id=sender_person_id,
                timezone=sender_timezone,
                slack_user_id=sender_slack_user_id,
            ),
            *(_thread_participant(identity, config) for identity in others),
        )
    )


async def _resolve_user_custom_instructions(login: str | None) -> str | None:
    """Load user-level custom agent instructions for the triggering user."""
    if not login:
        return None
    try:
        from openswe.dashboard.user_instructions import get_user_custom_instructions

        return await get_user_custom_instructions(login)
    except Exception:
        logger.debug("Failed to load user custom agent instructions", exc_info=True)
        return None


# A channel rule's kickoff run acts for no one and reads untrusted channel
# messages, so it only researches and replies in its own thread.
CHANNEL_KICKOFF_EXCLUDED_TOOLS: frozenset[str] = frozenset(
    {
        "task",
        "start_thread",
        "background_execute",
        "background_task",
        "monitor",
        "http_request",
        "expose_port",
        "listen_events",
        "open_pull_request",
        "link_pull_request",
        "request_pr_review",
        "recheck_pr_approval",
        "request_human_review",
        "assign_human_reviewer",
        "auto_assign_human_reviewer",
        "dismiss_human_review_request",
        "get_human_review_status",
        "expedite_pr_approval",
        "merge_expedited_pr",
        "request_rollout_check",
        "manage_baby_sit",
        "manage_thread",
        "reorder_thread_pins",
        "reorder_sidebar_threads",
        "slack_add_reaction",
        "slack_attach_html",
        "slack_offer_thread_reply",
        "slack_post_message",
        "slack_move_thread",
        "slack_breakout_thread",
        "slack_start_review_channel",
        "create_automation",
        "update_automation",
        "trigger_automation",
        "delete_automation",
        "bind_repository",
        "unbind_repository",
        "bind_slack_channel",
        "unbind_slack_channel",
        "bind_slack_channel_prefix",
        "unbind_slack_channel_prefix",
        "patch_settings",
        "publish_execution_image",
        "rebuild_execution_image",
        "snapshotctl",
        "save_user_skill",
        "delete_user_skill",
    }
)

# A reaction signals "seen, working on it" to a room. A DM is a two-person
# conversation where the reply itself is that signal, so reacting there is only
# clutter on every message the person sends.
DM_EXCLUDED_TOOLS: frozenset[str] = frozenset({"slack_add_reaction"})


def _is_subagent_excluded_tool(name: str) -> bool:
    """Return whether a tool requires the parent agent."""
    if name in SOURCE_FREE_SLACK_TOOLS:
        return False
    return name.startswith("slack_") or name in {
        "background_execute",
        "background_task",
        "monitor",
        # Only the parent's own turn can say where the work stands.
        "submit_thread_feedback",
        "submit_review_assessment_feedback",
        # The review page reads it from the parent's transcript.
        "add_review_comment",
        "record_dictation_transcript",
        "get_thread",
        "list_threads",
        "listen_events",
        "request_rollout_check",
        "request_terminal_command",
        "manage_thread",
        "reorder_thread_pins",
        "reorder_sidebar_threads",
        "read_only_sql",
        "execute_database_sql",
        "read_user_settings",
        "read_settings",
        "patch_settings",
        "read_usage",
        "add_managed_tools_server",
        "connect_managed_tools",
        "discover_managed_tools",
        "save_user_settings",
        "accept_proactive_offer",
        "record_proactive_offer",
        "list_projects",
        "create_project",
        "update_project",
        "share_project",
        "unshare_project",
        "move_thread_to_project",
        "save_user_instructions",
        "start_thread",
        "task",
    }


def _general_purpose_description() -> str:
    return (
        f"{GENERAL_PURPOSE_SUBAGENT['description']} "
        f"{prompt('system/general-purpose-subagent-suffix')}"
    )


# Workspace-admin tools; each declares where it may run with `@access`.
ADMIN_TOOLS = (
    list_integration_bindings,
    bind_repository,
    unbind_repository,
    bind_slack_channel,
    bind_slack_channel_prefix,
    unbind_slack_channel,
    unbind_slack_channel_prefix,
    list_automations,
    create_automation,
    update_automation,
    trigger_automation,
    delete_automation,
    publish_execution_image,
    read_execution_image,
    rebuild_execution_image,
    snapshotctl,
    save_organization_skill,
    delete_organization_skill,
    send_announcement,
)


MERGE_QUEUE_ADVISORY_TOOLS: Final = (
    merge_queue_advisory_status,
    merge_queue_advisory_quarantine,
    merge_queue_advisory_report,
    merge_queue_advisory_notify,
)

MERGE_QUEUE_WATCHDOG_TOOLS: Final = (
    merge_queue_cancel_validation,
    merge_queue_recovery_status,
)
MERGE_QUEUE_RECOVERY_TOOLS: Final = (
    merge_queue_quarantine_test,
    merge_queue_recover,
    merge_queue_resume,
    merge_queue_follow_up,
    merge_queue_notify,
)

# Every tool the agent may offer; each run's plan offers those it keeps (``agent_catalog``),
# and a call answered without the plan finds its tool here by name.
AGENT_TOOLS: Final = (
    *MERGE_QUEUE_WATCHDOG_TOOLS,
    *MERGE_QUEUE_RECOVERY_TOOLS,
    *MERGE_QUEUE_ADVISORY_TOOLS,
    merge_queue_repair_progress,
    merge_queue_dequeue,
    merge_queue_escalate_watchdog,
    http_request,
    fetch_url,
    transcribe_audio,
    background_execute,
    background_task,
    monitor,
    publish_artifact,
    preview_app,
    publish_app,
    save_user_instructions,
    save_user_settings,
    accept_proactive_offer,
    record_proactive_offer,
    list_projects,
    create_project,
    update_project,
    share_project,
    unshare_project,
    move_thread_to_project,
    save_user_skill,
    delete_user_skill,
    list_threads,
    search_pull_requests,
    get_thread,
    manage_thread,
    reorder_sidebar_threads,
    reorder_thread_pins,
    task_status,
    message_task_thread,
    control_worker,
    start_thread,
    manage_baby_sit,
    switch_to_performance_model,
    expedite_pr_approval,
    merge_expedited_pr,
    request_human_review,
    assign_human_reviewer,
    auto_assign_human_reviewer,
    dismiss_human_review_request,
    get_human_review_status,
    open_pull_request,
    link_pull_request,
    output_iframe,
    create_sandbox_file_download_url,
    expose_port,
    read_user_settings,
    read_settings,
    patch_settings,
    read_usage,
    request_pr_review,
    recheck_pr_approval,
    add_managed_tools_server,
    connect_managed_tools,
    discover_managed_tools,
    upload_session,
    schedule_thread_wakeup,
    request_rollout_check,
    request_terminal_command,
    listen_events,
    list_event_types,
    slack_add_reaction,
    slack_attach_html,
    slack_offer_thread_reply,
    slack_list_channel_members,
    slack_list_channels,
    slack_search_channel_directory,
    slack_move_thread,
    slack_no_reply_needed,
    slack_post_message,
    slack_read_channel_messages,
    slack_read_thread_messages,
    slack_reply,
    slack_search,
    slack_breakout_thread,
    submit_thread_feedback,
    submit_review_assessment_feedback,
    propose_review_comment,
    propose_pr_review,
    add_review_comment,
    record_dictation_transcript,
    *ADMIN_TOOLS,
    local_ls,
    local_read_file,
    local_write_file,
    local_execute,
    local_import_file,
    local_export_file,
    read_only_sql,
    execute_database_sql,
    write_database_rows,
    manage_model_defaults,
    manage_review_apps,
    upgrade_app_installs,
    list_slack_bots,
    allow_slack_bot,
    remove_slack_bot,
)

# Offered to the model in every agent run, whether or not the run may use them, so the
# tools offered stay the same from run to run; a run that may not use one refuses it.
ALWAYS_OFFERED_TOOLS: Final = (
    background_execute,
    connect_managed_tools,
    control_worker,
    message_task_thread,
    monitor,
    record_dictation_transcript,
    slack_no_reply_needed,
    slack_reply,
    switch_to_performance_model,
)


async def _admin_thread(config: RunnableConfig, profile_login: str | None) -> bool:
    """Whether this run may manage Robin defaults and organization skills."""
    return await actor_has_admin_context(RunConfig.from_config(config), login=profile_login)


def _writes_database_rows() -> bool:
    """Whether this deployment's runs may repair data, which only preview and staging allow."""
    return ENV.OPENSWE_ENV.optional() in {"preview", "staging"}


@cache
def agent_tools_by_name() -> Mapping[str, BaseTool]:
    """Every tool this deployment's agent may offer, a review walkthrough's of either mode included.

    Each tool checks who may call it as it runs; what this deployment withholds from
    every run stays out of reach here too.
    """
    tools = [
        *(
            tool
            for tool in AGENT_TOOLS
            if _writes_database_rows() or tool not in (execute_database_sql, write_database_rows)
        ),
        *apply_tool_descriptions(
            [
                plan_walkthrough.walkthrough_plan_chunk,
                plan_walkthrough.walkthrough_split_hunks,
                plan_walkthrough.walkthrough_move_to_other,
            ]
        ),
    ]
    built = (tool if isinstance(tool, BaseTool) else as_tool(tool) for tool in tools)
    return {tool.name: tool for tool in built}


# How long a process serves the MCP tools it listed for a person, or for the bot, as they
# are; how long it still serves them while it lists them again in the background; and for
# how many at once.
_INTEGRATIONS_TTL_SECONDS: Final = 300.0
_INTEGRATIONS_MAX_AGE_SECONDS: Final = 3600.0
_INTEGRATIONS_LIMIT: Final = 128
# When each was listed, on the monotonic clock.
_integrations: dict[str | None, tuple[float, dict[str, BaseTool]]] = {}
type _ListingKey = tuple[asyncio.AbstractEventLoop, str | None]
_integration_loads: dict[_ListingKey, asyncio.Task[dict[str, BaseTool]]] = {}
# What a tool call found kept: a current listing; one served while it is listed again;
# one past its TTL that the caller would not take; one too old to serve; none; or one the
# caller asked to replace.
type IntegrationLookup = Literal["hit", "stale", "outdated", "expired", "miss", "fresh"]


def _keep_integrations(key: str | None, tools: dict[str, BaseTool]) -> None:
    """Keep ``tools`` for a while, dropping what is too old to serve and then the oldest
    past the limit."""
    now = time.monotonic()
    for old in [
        k
        for k, (listed, _tools) in _integrations.items()
        if now - listed >= _INTEGRATIONS_MAX_AGE_SECONDS
    ]:
        del _integrations[old]
    _integrations.pop(key, None)
    while len(_integrations) >= _INTEGRATIONS_LIMIT:
        del _integrations[next(iter(_integrations))]
    _integrations[key] = (now, tools)


async def integration_tools(
    config: RunnableConfig, *, fresh: bool = False, current: bool = False
) -> Mapping[str, BaseTool]:
    """The MCP tools the run may call, by name, loaded as its plan loads them; ``fresh``
    lists them again rather than reuse what this replica kept.

    A listing past its TTL is still served, and listed again in the background: each tool
    checks its connection as it runs, so an old listing can never reach one that was
    disabled, moved or narrowed since. Its tools' schemas may be older than the ones the
    run was shown, though, so a call one of them turns away asks again with ``current``,
    which waits for that listing rather than take the one past its TTL."""
    try:
        login = await private_credential_login(config)
    except Exception:
        logger.exception("Cannot resolve thread credential scope; omitting MCP tools")
        return {}
    previous = _integrations.get(login)
    lookup: IntegrationLookup = "fresh" if fresh else "miss"
    age: float | None = None
    if previous is not None:
        age = time.monotonic() - previous[0]
        if not fresh:
            lookup = (
                "hit"
                if age < _INTEGRATIONS_TTL_SECONDS
                else "expired"
                if age >= _INTEGRATIONS_MAX_AGE_SECONDS
                else "outdated"
                if current
                else "stale"
            )
    cfg = RunConfig.from_config(config)
    logger.info(
        "MCP tool listing looked up",
        extra={
            "thread_id": cfg.thread_id,
            "mcp_listing_lookup": lookup,
            "mcp_listing_age_seconds": None if age is None else round(age),
        },
    )
    if previous is not None and lookup == "hit":
        return previous[1].copy()

    # Parallel calls can land together on a replica that didn't start the run.
    key = (asyncio.get_running_loop(), login)
    listing = _integration_loads.get(key)
    if listing is None:
        listing = _integration_loads[key] = asyncio.create_task(
            AgentMcpCatalog.for_call(cfg.thread_id or "", login, lookup)
        )
        listing.add_done_callback(lambda done: AgentMcpCatalog.finish(key, done))
    if previous is not None and lookup == "stale":
        return previous[1].copy()
    return (await asyncio.shield(listing)).copy()


async def _mcp_tools_for(
    credential_login: str | None, *, listing_wait: float | None = None, connectable: bool = True
) -> MCPTools:
    """The owner's LMT kit in a private thread, or Robin's bot kit otherwise."""
    if not credential_login:
        return await load_mcp_tools(BotTools().source(), listing_wait=listing_wait)
    personal = PersonalTools(credential_login)
    tools = load_mcp_tools(personal.source(), listing_wait=listing_wait)
    if not connectable:
        return await tools
    result, result_connectable = await asyncio.gather(tools, personal.connectable())
    result.connectable = result_connectable
    return result


async def _run_mcp_tools(
    thread_id: str,
    credential_login: str | None,
    *,
    listing_wait: float | None = None,
    connectable: bool = True,
    lookup: IntegrationLookup | None = None,
) -> MCPTools:
    """The MCP tools the run may use; ``lookup`` is what the tool call that lists them
    found kept, which tells a listing a call waited for from a ``stale`` one it did not."""
    async with aphase(thread_id, "factory.mcp_tools", lookup=lookup):
        return await _mcp_tools_for(
            credential_login, listing_wait=listing_wait, connectable=connectable
        )


class AgentMcpCatalog:
    """Discovery in progress for an agent run, with the run's tool filters."""

    @staticmethod
    async def for_call(
        thread_id: str, login: str | None, lookup: IntegrationLookup
    ) -> dict[str, BaseTool]:
        previous = _integrations.get(login)
        # Only the startup prompt needs the list of services the owner could connect.
        tools = await _run_mcp_tools(thread_id, login, connectable=False, lookup=lookup)
        by_name = {tool.name: tool for tool in tools}
        if tools.reusable and _integrations.get(login) is previous:
            _keep_integrations(login, by_name)
        return by_name

    @staticmethod
    def finish(key: _ListingKey, listing: asyncio.Task[dict[str, BaseTool]]) -> None:
        _integration_loads.pop(key, None)
        if not listing.cancelled() and (error := listing.exception()) is not None:
            logger.warning("MCP tool lookup failed", exc_info=error)

    @staticmethod
    async def discover(
        thread_id: str,
        config: RunnableConfig,
        cfg: RunConfig,
        scope: Awaitable[tuple[str | None, bool]],
        *,
        listing_wait: float,
        connectable: bool,
        turn: AgentTurnSettings | None = None,
    ) -> MCPTools:
        login, known = await scope
        if not known or (turn is not None and login != turn.credential_login):
            return MCPTools()
        previous = _integrations.get(login)
        tools = await _run_mcp_tools(
            thread_id, login, listing_wait=listing_wait, connectable=connectable
        )
        # Share a complete listing before applying this run's filters. A slower
        # discovery must not replace a newer listing fetched by a tool call.
        if tools.reusable and _integrations.get(login) is previous:
            _keep_integrations(login, {tool.name: tool for tool in tools})
        return tools.without("status_page_update") if cfg.source == "incidents_agent" else tools

    @classmethod
    async def late(
        cls, config: RunnableConfig, turn: AgentTurnSettings, *, wait: float
    ) -> MCPTools:
        if not turn.mcp_pending:
            return MCPTools()
        cfg = RunConfig.from_config(config)
        discovery = asyncio.create_task(
            cls.discover(
                cfg.thread_id or "",
                config,
                cfg,
                _credential_scope(config),
                listing_wait=wait,
                connectable=False,
                turn=turn,
            )
        )
        return await MCPTools.within(discovery, wait + 1)


# The sandbox's file and shell tools, which code mode offers directly as well.
SANDBOX_TOOL_NAMES = frozenset({*FILESYSTEM_TOOL_NAMES, "delete", "background_execute"})
# Never called from code: subagents, the replies a run waits on, and tools whose
# results update graph state, which a call from code drops.
_NOT_FROM_CODE = frozenset({"task"}) | frozenset(
    {
        "slack_reply",
        "slack_no_reply_needed",
        "add_managed_tools_server",
        "connect_managed_tools",
        "switch_to_performance_model",
        "record_dictation_transcript",
        "record_human_input",
        "request_terminal_command",
        "control_worker",
        "message_task_thread",
    }
)
# Everyday tools code mode still offers the model directly. Every other tool it calls
# from code, where the run's tools can differ from person to person and run to run without
# changing the tools offered to the model, which the provider's prompt cache keys on.
_DIRECT_IN_CODE_MODE = SANDBOX_TOOL_NAMES | {
    SEARCH_TOOLS,
    "monitor",
    "fetch_url",
    "transcribe_audio",
}
# Tools the code arm of the tool-mode experiment still offers directly: `eval` returns
# text, so an image read from code never reaches the model.
DIRECT_IN_CODE_ARM = frozenset({"read_file"})


def callable_from_code(name: str) -> bool:
    """Whether code mode can offer a tool as ``tools.<camelCaseName>``."""
    return name not in _NOT_FROM_CODE and is_valid_ptc_tool_name(name)


def direct_and_from_code(name: str) -> bool:
    """Whether code mode offers a tool from code while keeping its schema on the model's list."""
    return callable_from_code(name) and name in _DIRECT_IN_CODE_MODE


def code_name(name: str) -> str | None:
    """The name code mode calls a tool by, as ``tools.<name>``, if it can."""
    return to_camel_case(name) if callable_from_code(name) else None


_QUICK_CALLS = frozenset(
    {"get_thread", "list_threads", "slack_read_channel_messages", "slack_read_thread_messages"}
)


def call_seconds(name: str) -> float | None:
    """How long a call of a tool may take, when shorter than a tool call's allowance."""
    return QUICK_CALL_SECONDS if name in _QUICK_CALLS else None


# Tools whose call waits for the other calls of its turn, such as the findings a review
# publishes.
_RUNS_LAST = frozenset({"publish_review"})


def runs_last(name: str) -> bool:
    """Whether a call of a tool waits for the other calls of its turn to finish first."""
    return name in _RUNS_LAST


def code_only(name: str) -> bool:
    """Whether code mode offers a tool only from code, keeping its schema off the model's list."""
    return callable_from_code(name) and name not in _DIRECT_IN_CODE_MODE


# Tools that read nothing of the backend's, which MDA runs itself from their spec
# (``mda/rt/local_tools.py``). The backend keeps their implementations, for runtimes
# that call them as operations and for its own MCP server.
_RUNTIME_TOOLS = frozenset(
    {
        "fetch_url",
        "http_request",
        "slack_no_reply_needed",
        "record_dictation_transcript",
        "record_human_input",
        "propose_review_comment",
        "propose_pr_review",
    }
)


def runtime_runs(name: str) -> bool:
    """Whether the run's runtime runs a tool itself rather than calling its operation."""
    return name in _RUNTIME_TOOLS


def _integration_middleware(
    mcp_tools: Sequence[BaseTool], reserved_names: set[str]
) -> DynamicToolMiddleware | None:
    candidate = DynamicToolMiddleware({"MCPs": mcp_tools}, reserved_names=reserved_names)
    return candidate if candidate.has_groups else None


async def _timed[T](thread_id: str | None, name: str, work: Awaitable[T]) -> T:
    async with aphase(thread_id, name):
        return await work


async def _credential_scope(config: RunnableConfig) -> tuple[str | None, bool]:
    """Whose personal integrations the run may use, and whether that could be told."""
    try:
        return await private_credential_login(config), True
    except Exception:
        logger.exception("Cannot resolve thread credential scope; omitting MCP tools")
        return None, False


async def _thread_settings(thread_id: str) -> tuple[ThreadSettings, bool]:
    return normalize_thread_settings(await load_thread_settings(client, thread_id))


async def _cached_profile(profile_login: str | None):
    if not profile_login:
        return None
    return await ttl_cache.cached(
        PROFILES.cache_key(profile_login), 30, lambda: load_profile(profile_login)
    )


def _initial_reply_surface(cfg: RunConfig) -> ReplySurface:
    """Where this run owes its answer, before anything moves mid-run."""
    if cfg.source in {DASHBOARD_SOURCE, "github"} or not cfg.slack_context:
        return WEB_REPLY_SURFACE
    return SLACK_REPLY_SURFACE


def _slack_concierge_run(cfg: RunConfig) -> bool:
    """Whether this run answers in a bot DM its owner runs in concierge mode."""
    return (
        cfg.slack_context
        and cfg.slack_thread is not None
        and is_concierge_thread(cfg.slack_thread.channel_context, cfg.slack_thread.thread_ts)
    )


def _make_model_or_defer(
    model_id: str,
    *,
    gateway: GatewayBearer | None = None,
    **kwargs: Any,
) -> BaseChatModel:
    try:
        return make_model(model_id, gateway=gateway, **kwargs)
    except Exception as e:  # noqa: BLE001
        logger.warning("Deferring model setup failure for %s", model_id, exc_info=True)
        return make_deferred_error_model(e, model_id=model_id)


class PrepareAgentRunMiddleware(BasePrepareRunMiddleware):
    """Ready an agent run's turn: its prompt and model, and who it speaks with.

    Built from what starting the run decided (``AgentTurnSettings``), so preparing a turn
    plans nothing. MDA's loop classifies the route alongside this. A thread
    whose sandbox MDA keeps (``sandbox_id``, its name) is not reached here: its work dir is
    the sandbox's own, and MDA readied the sandbox as it opened it. Nor is one MDA is still
    opening (``sandbox_pending``), which the thread is bound to only after the turn is ready.
    """

    def __init__(
        self,
        config: RunnableConfig,
        turn: AgentTurnSettings,
        *,
        repo_instructions: str | None,
        sandbox_id: str | None = None,
        sandbox_pending: bool = False,
        memory_guidance: bool = True,
    ) -> None:
        cfg = RunConfig.from_config(config)
        if cfg.thread_id is None:
            raise ValueError("An agent run needs a thread")
        self._config = config
        self._turn = turn
        self._thread_id = cfg.thread_id
        self._sandbox_id = sandbox_id
        self._sandbox_pending = sandbox_pending
        self._memory_guidance = memory_guidance
        self._saved_requested_model = turn.saved_requested_model
        self._requested_models = (
            available_requested_models(fable_enabled=turn.fable_enabled)
            if turn.offers_requested_models
            else None
        )
        self._profile_login = turn.profile_login
        self._credential_login = turn.credential_login
        self._repo_instructions = repo_instructions
        self._model_id = cfg.resolved_agent_model_id or ""
        self._effort = cfg.resolved_agent_effort
        self._source = cfg.source or "dashboard"
        self._user_email = cfg.user_email or ""
        self._draft_prs = cfg.draft_prs
        self._admin = turn.admin
        self._sole_writer = turn.sole_writer
        self._routing_defaults = dict(turn.route_models)
        self._tool_catalog_note = catalog_note(
            turn.tool_discovery_failures,
            turn.connectable_managed_services,
            turn.loading_mcp_connections,
            pending=turn.mcp_pending,
        )

    @cached_property
    def _title_model(self) -> BaseChatModel:
        turn = self._turn
        anthropic = turn.title_model_id.startswith("anthropic:")
        kwargs = provider_model_kwargs(
            turn.title_model_id,
            turn.title_effort,
            max_tokens=(
                ANTHROPIC_TITLE_GENERATION_MAX_TOKENS if anthropic else TITLE_GENERATION_MAX_TOKENS
            ),
        )
        kwargs.update(timeout=TITLE_REQUEST_TIMEOUT_SECONDS, max_retries=TITLE_REQUEST_MAX_RETRIES)
        if anthropic:
            kwargs.pop("thinking", None)
        return _make_model_or_defer(
            turn.title_model_id,
            gateway=LangSmithModelAccess.for_run(self._config).bearer(),
            **kwargs,
        )

    @staticmethod
    def _audience_for(
        cfg: RunConfig,
        *,
        source: str,
        profile_login: str | None,
        credential_login: str,
    ) -> RecentContextAudience | None:
        if (
            cfg.background_task_completion
            or not profile_login
            or (cfg.slack_thread is not None and cfg.slack_thread.triggering_bot_id)
        ):
            return None
        private_owner = credential_login.lower() == profile_login.lower()
        if source == "dashboard":
            return "private" if private_owner else None
        if source != "slack" or cfg.slack_thread is None:
            return None
        channel_context = cfg.slack_thread.channel_context
        if is_dm_channel(channel_context):
            return "private" if private_owner else None
        if (
            channel_context is not None
            and channel_context.is_im is False
            and channel_context.is_mpim is False
            and cfg.slack_thread.team_id
            and cfg.slack_thread.channel_id
        ):
            return "shared_slack"
        return None

    def _recent_context_audience(self, cfg: RunConfig) -> RecentContextAudience | None:
        return self._audience_for(
            cfg,
            source=self._source,
            profile_login=self._profile_login,
            credential_login=self._credential_login or "",
        )

    def _prepare_config_fingerprint(self) -> Any:
        cfg = RunConfig.from_config(self._config)
        return {
            "credential_login": self._credential_login,
            "invocation_id": cfg.invocation_id,
            "thread_id": self._thread_id,
            "source": self._source,
            "repo": cfg.repo.model_dump() if cfg.repo else None,
            "draft_prs": self._draft_prs,
            "memory_guidance": self._memory_guidance,
            "model": self._model_id,
            "effort": self._effort,
        }

    @staticmethod
    def _sender_subject_id(state: PrepareRunState, sender_id: str | None) -> str | None:
        """The entity the sender context describes: the latest human message's sender."""
        if sender_id is not None:
            return sender_id
        return next(
            (
                candidate_id
                for candidate in reversed(state.get("messages") or [])
                if isinstance(candidate, HumanMessage)
                and (provenance := Provenance.of(candidate)) is not None
                and provenance.human
                and (candidate_id := provenance.sender)
            ),
            None,
        )

    def _identity_config(self, state: PrepareRunState) -> JsonObject:
        """The run config to read the sender's identity from, minus a Slack sender not theirs."""
        config = as_json_object(self._config)
        if self._sent_from_slack(state):
            return config
        configurable = as_json_object(config.get("configurable"))
        slack = {
            key: value
            for key, value in as_json_object(configurable.get("slack_thread")).items()
            if not key.startswith("triggering_user")
        }
        return {**config, "configurable": {**configurable, "slack_thread": slack}}

    @staticmethod
    def _sent_from_slack(state: PrepareRunState) -> bool:
        """Whether the newest person or Slack bot message came from Slack, not Web or a relay."""
        for candidate in reversed(state.get("messages") or []):
            provenance = Provenance.of(candidate) if isinstance(candidate, HumanMessage) else None
            if provenance is not None and (
                provenance.human or provenance.sender.startswith("system:slack-bot-")
            ):
                return provenance.surface in {None, "slack"}
        return True

    @staticmethod
    def _participants_messages(
        state: PrepareRunState, participants: Sequence[ThreadParticipant]
    ) -> list[Any]:
        """One person block per participant, sent when theirs is not already visible."""
        visible = visible_dynamic_context_hashes(state)
        ordered = sorted(
            participants,
            key=lambda candidate: (candidate.identity.display_name.lower(), candidate.person_id),
        )
        blocks = [person_introduction(p.as_person()) for p in ordered]
        return [block for block in blocks if dynamic_context_hash(block["content"]) not in visible]

    async def _prepare(self, state: PrepareRunState, runtime: Runtime) -> dict[str, object]:
        decision = ModelSelectionDecision(requested_model=self._saved_requested_model)
        cfg = RunConfig.from_config(self._config)
        if cfg.model_selection == "explicit":
            decision.reason = "explicit_selection"
        elif (
            cfg.source == "dashboard"
            and cfg.model_selection == "auto"
            and cfg.model_selection_changed
        ):
            decision.reason = "deliberate_auto_reset"
        elif self._saved_requested_model:
            decision.outcome = "reused_saved_choice"
            decision.reason = "saved_opening_request"
            decision.pin_persisted = True
        async with (
            run_tracing(self._config.get("metadata") or {}),
            model_selection_trace() as span,
        ):
            prepared: dict[str, object] = {}
            try:
                prepared = await self._prepare_with_decision(state, runtime, decision)
                return prepared
            finally:
                span.end(
                    outputs={
                        "requested_model": decision.requested_model,
                        "classifier": vars(decision.classifier),
                        "requested_effort": decision.requested_effort,
                        "effort_classifier": vars(decision.effort_classifier),
                        "outcome": decision.outcome,
                        "reason": decision.reason,
                        "pin_persisted": decision.pin_persisted,
                        "selected_model_id": prepared.get("selected_model_id"),
                        "selected_effort": prepared.get("selected_effort"),
                        "route": prepared.get("model_route"),
                    },
                    error=None if prepared else "Model selection preparation failed",
                )

    async def _rejoin(self, state: PrepareRunState, runtime: Runtime) -> None:  # noqa: ARG002
        await resolve_github_token(self._config, self._thread_id)

    def _prepared_work_dir(
        self, bound: Mapping[str, object], sandbox: Mapping[str, object]
    ) -> str | None:
        """Use the directory MDA will ready when it opened the bound sandbox."""
        if sandbox.get("sandbox_owner") == "external":
            configured = sandbox.get("sandbox_work_dir")
            return configured if isinstance(configured, str) else ""
        if self._sandbox_pending:
            return sandbox_setup.WORK_DIR
        if self._sandbox_id is None:
            return None
        if self._turn.coordinator_thread_id is not None and (
            sandbox.get("sandbox_owner") != "mda"
            or sandbox.get("sandbox_id") != self._sandbox_id
            or bound.get("sandbox_id") != self._sandbox_id
        ):
            return None
        return sandbox_setup.WORK_DIR

    async def _attach_sandbox(
        self, identity: asyncio.Task[CollaboratorIdentity | None], bound: Mapping[str, object]
    ) -> tuple[CollaboratorIdentity | None, SandboxBackendProtocol]:
        """Connect to the sandbox the thread is ``bound`` to, alongside ``identity``."""
        sandbox_proxy = get_or_create_sandbox_backend_proxy(self._thread_id)
        sandbox_proxy.follow(bound.get("sandbox_id"))
        sandbox_task = asyncio.create_task(
            retry_transient_sandbox_errors(
                sandbox_proxy.ready,
                description="Sandbox attach",
                max_elapsed=SANDBOX_ATTACH_MAX_ELAPSED,
            )
        )
        try:
            async with aphase(self._thread_id, "prepare.await_sandbox"):
                return await asyncio.gather(identity, sandbox_task)
        except (SandboxUnreachableError, SandboxRetryableConnectionError) as exc:
            # The run is about to die with no sandbox; make sure the user hears
            # why rather than getting silence.
            await post_sandbox_unreachable_notification(
                self._config or {},
                sandbox_id=exc.sandbox_id if isinstance(exc, SandboxUnreachableError) else None,
                handed_to_mda=isinstance(exc, SandboxHandedOverError),
            )
            raise

    async def _requested_model(
        self, state: PrepareRunState, decision: ModelSelectionDecision
    ) -> tuple[str | None, str | None]:
        """The model and effort the thread's opening message asked for, which its first turn
        classifies and saves and every later turn reads back; the run then runs on them."""
        requested_model: str | None = None
        requested_effort: str | None = None
        if self._requested_models is not None:
            models = self._requested_models
            settings = (await load_thread_settings(client, self._thread_id)).copy()
            if not settings.get("model_handoff_complete"):
                handoff_config = RunConfig.from_config(self._config)
                handoff = await infer_requested_model(
                    messages=state.get("messages") or [],
                    requested_models=self._requested_models,
                    performance_model=self._routing_defaults.get("performance"),
                    decision=decision.classifier,
                    effort_decision=decision.effort_classifier,
                    slack_event_ts=(
                        handoff_config.slack_thread.triggering_event_ts
                        if handoff_config.slack_thread is not None
                        else None
                    ),
                )
                decision.outcome = "classifier_failure" if handoff is None else "no_request"
                decision.reason = (
                    "no_model_request" if handoff is not None else decision.classifier.reason
                )
                if decision.classifier.outcome == "low_confidence":
                    decision.outcome = "low_confidence"
                if handoff is not None:
                    requested_model = handoff.requested_model
                    requested_effort = handoff.requested_effort
                    decision.requested_effort = requested_effort
                    decision.requested_model = requested_model
                    if handoff.unavailable_model or (
                        requested_model and requested_model not in self._requested_models
                    ):
                        decision.outcome = "unavailable_request"
                        decision.reason = "model_unavailable"
                        raise ValueError(
                            "The requested runtime model is unavailable; select an available model."
                        )
                if handoff is not None and handoff.unavailable_effort:
                    decision.outcome = "unavailable_request"
                    decision.reason = "effort_unavailable"
                    raise ValueError("The requested reasoning effort is unavailable.")
                if requested_effort is not None:
                    requested_model = requested_model or self._model_id
                    decision.requested_model = requested_model
                    option = self._requested_models.get(requested_model)
                    if option is None:
                        decision.outcome = "unavailable_request"
                        decision.reason = "model_unavailable"
                        raise ValueError(
                            "Choose an available runtime model to set its reasoning effort."
                        )
                    if requested_effort not in option["efforts"]:
                        decision.outcome = "incompatible_request"
                        decision.reason = "effort_unsupported"
                        raise ValueError(
                            f"The requested reasoning effort {requested_effort!r} is not supported "
                            f"by {option['label']}; choose from {', '.join(option['efforts'])}."
                        )
                settings["model_handoff_complete"] = True
                settings["requested_model"] = requested_model
                if requested_model:
                    option = self._requested_models[requested_model]
                    if not option["supports_images"] and any(
                        block.get("type") == "image"
                        for message in state.get("messages", [])
                        if isinstance(message, HumanMessage)
                        for block in message.content_blocks
                    ):
                        decision.outcome = "incompatible_request"
                        decision.reason = "image_input_unsupported"
                        raise ValueError(
                            "The requested runtime model does not support image input; "
                            "select an image-capable model."
                        )
                    settings.update(
                        model_id=requested_model,
                        effort=requested_effort or option["default_effort"],
                        model_routing_enabled=False,
                    )
                try:
                    await store_thread_settings(client, self._thread_id, settings, strict=True)
                except Exception:
                    decision.outcome = "persistence_failure"
                    decision.reason = "settings_write_failed"
                    raise
                decision.pin_persisted = bool(requested_model)
            else:
                models = available_requested_models(
                    fable_enabled=self._turn.fable_enabled, include_hidden=True
                )
                requested_model = settings.get("requested_model")
                if requested_model not in models:
                    requested_model = None
                decision.requested_model = requested_model
                decision.outcome = "reused_saved_choice" if requested_model else "not_classified"
                decision.reason = (
                    "saved_opening_request" if requested_model else "handoff_already_complete"
                )
                decision.pin_persisted = bool(requested_model)
            if requested_model:
                option = models[requested_model]
                requested_effort = settings.get("effort") or option["default_effort"]
                decision.requested_effort = requested_effort
                if decision.outcome != "reused_saved_choice":
                    decision.outcome = "accepted_request"
                    decision.reason = "validated_and_persisted"
                self._model_id = requested_model
                self._effort = requested_effort
        return requested_model, requested_effort

    async def _github_token(self) -> str:
        async with aphase(self._thread_id, "prepare.github_token"):
            github_token, _expires_at = await resolve_github_token(self._config, self._thread_id)
        return github_token

    async def _prepare_with_decision(
        self, state: PrepareRunState, runtime: Runtime, decision: ModelSelectionDecision
    ) -> dict[str, object]:  # noqa: ARG002
        schedule_thread_title_generation(
            thread_id=self._thread_id,
            messages=state.get("messages") or [],
            model=self._title_model,
            client=client,
            user_id=self._turn.profile_user_id,
        )
        configurable = (self._config or {}).get("configurable") or {}
        configurable["draft_prs"] = self._draft_prs
        cfg = RunConfig.parse(configurable)
        kept_prompt = SystemPrompt.from_state(state)
        # What the run reads about its thread and its sender is the same whatever model it
        # asked for, so a thread's first turn reads it while it classifies that.
        resolving_token = asyncio.create_task(self._github_token())
        needs_identity = not self._profile_login or (
            self._source == "slack"
            and cfg.slack_thread is not None
            and bool(cfg.slack_thread.triggering_bot_id)
        )
        triggering_user_identity_task = (
            asyncio.create_task(
                self._triggering_user_identity(self._identity_config(state), resolving_token)
            )
            if needs_identity
            else None
        )
        sandbox_metadata = asyncio.create_task(self._sandbox_metadata())
        participants = asyncio.create_task(
            self._sender_participants(state, cfg, triggering_user_identity_task)
        )
        rendered_prompt = (
            asyncio.create_task(self._render_system_prompt_for(cfg, sandbox_metadata))
            if kept_prompt is None
            else None
        )
        recent_threads = asyncio.create_task(self._recent_threads(cfg))
        defaults_task = asyncio.create_task(cached_settings())
        reads: list[asyncio.Task[object]] = [
            resolving_token,
            *([triggering_user_identity_task] if triggering_user_identity_task is not None else []),
            sandbox_metadata,
            participants,
            *([rendered_prompt] if rendered_prompt is not None else []),
            recent_threads,
            defaults_task,
        ]
        try:
            return await self._prepared(
                state,
                decision,
                cfg,
                configurable,
                resolving_token=resolving_token,
                triggering_user_identity_task=triggering_user_identity_task,
                sandbox_metadata=sandbox_metadata,
                participants=participants,
                rendered_prompt=rendered_prompt,
                kept_prompt=kept_prompt,
                recent_threads=recent_threads,
                defaults_task=defaults_task,
            )
        except BaseException as exc:
            for read in reads:
                read.cancel()
            for unread in await asyncio.gather(*reads, return_exceptions=True):
                if isinstance(unread, Exception) and unread is not exc:
                    logger.warning(
                        "A read preparing the run failed unread",
                        extra={"agent_thread_id": self._thread_id},
                        exc_info=unread,
                    )
            raise

    async def _prepared(
        self,
        state: PrepareRunState,
        decision: ModelSelectionDecision,
        cfg: RunConfig,
        configurable: dict[str, object],
        *,
        resolving_token: asyncio.Task[str],
        triggering_user_identity_task: asyncio.Task[CollaboratorIdentity | None] | None,
        sandbox_metadata: asyncio.Task[tuple[Mapping[str, object], Mapping[str, object]]],
        participants: asyncio.Task[list[ThreadParticipant]],
        rendered_prompt: asyncio.Task[SystemPrompt] | None,
        kept_prompt: SystemPrompt | None,
        recent_threads: asyncio.Task[str],
        defaults_task: asyncio.Task[Settings],
    ) -> dict[str, object]:
        """The turn's preparation from the reads ``_prepare_with_decision`` started.

        They are awaited in the order they were once made, after the model the turn asked for,
        so whichever fails first raises as before.
        """
        requested_model, requested_effort = await self._requested_model(state, decision)
        execution = ExecutionProfile.current()
        await resolving_token
        bound, sandbox_meta = await sandbox_metadata
        external_sandbox = sandbox_meta.get("sandbox_owner") == "external"
        work_dir = self._prepared_work_dir(bound, sandbox_meta)
        # Files a Slack message brought are written once the sandbox is bound: by this turn's
        # preparation where MDA opened the sandbox first, or by ``bind_sandbox`` where MDA
        # opens it behind preparation.
        if work_dir is None or (
            (external_sandbox or not self._sandbox_pending) and slack_files_pending(bound)
        ):
            identity_task = triggering_user_identity_task or asyncio.create_task(
                self._triggering_user_identity(self._identity_config(state), resolving_token)
            )
            _identity, sandbox_backend = await self._attach_sandbox(identity_task, bound)
            if work_dir is None and isinstance(sandbox_backend, TimeoutLangSmithSandbox):
                sandbox_backend.reset_git_identity(
                    await ThreadMetadata.model_validate(bound).git_identity()
                )
            async with aphase(self._thread_id, "prepare.slack_files"):
                await upload_files(self._thread_id, bound, sandbox_backend)
            if work_dir is None:
                async with aphase(self._thread_id, "prepare.work_dir"):
                    work_dir = await resolve_sandbox_work_dir(sandbox_backend)
        elif triggering_user_identity_task is not None:
            await triggering_user_identity_task
        if stale_execution := take_stale_boot(self._thread_id):
            await StaleExecutionReporter.report(self._thread_id, stale_execution)
        # A dashboard switched back to Auto drops the route the thread kept.
        reroute = (
            not requested_model
            and cfg.source == "dashboard"
            and cfg.model_selection == "auto"
            and cfg.model_selection_changed
        )
        attribution_model_id, attribution_effort = self._routing_defaults.get(
            "default", (self._model_id, self._effort)
        )
        configurable["resolved_agent_model_id"] = attribution_model_id
        configurable["resolved_agent_effort"] = attribution_effort
        sender_messages = self._participants_messages(state, await participants)
        defaults = await defaults_task
        system_prompt_now = await rendered_prompt if rendered_prompt is not None else kept_prompt
        prompt_repo_guidance = system_prompt_now is None or system_prompt_now.repo_guidance
        # A thread's system prompt never changes once rendered, so everything after it stays
        # cached. One rendered without a repository that later works in one gets the repository
        # workflows as an appended context block instead, and keeps them from then on. A run
        # MDA mounts no memory on gets a note that the prompt's memory guidance does not apply.
        appended_repo_guidance = not prompt_repo_guidance and (
            state.get("repo_guidance_appended") is True or cfg.repo is not None or external_sandbox
        )
        turn = TurnContext(
            working_dir=work_dir,
            source="background_task" if cfg.background_task_completion else self._source,
            slack_context=cfg.slack_context,
            slack_reply_route=_initial_reply_surface(cfg) == SLACK_REPLY_SURFACE,
            automation_slack_reply=cfg.source == "schedule"
            and cfg.automation_slack_reply is not None,
            slack_ask=cfg.slack_ask_mode,
            slack_by_the_way=cfg.slack_ask_mode and bool(cfg.slack_by_the_way_thread_ts),
            slack_breakout=cfg.slack_breakout is True,
            slack_follow_up_suggestions=_slack_concierge_run(cfg)
            or defaults.get("slack_follow_up_suggestions") is True,
            implementation_walkthrough_enabled=defaults.get("implementation_walkthrough_enabled")
            is True,
            local_access=bool(cfg.local_access_bridge_id),
            moved_off_mac=bound.get(MOVED_OFF_MAC_KEY) is True,
            sandbox_replaced=isinstance(bound.get(SANDBOX_REPLACED_KEY), str),
            external_sandbox=external_sandbox,
            tool_catalog_note=self._tool_catalog_note,
            recent_threads=await recent_threads,
            repo_guidance=prompt_repo_guidance or appended_repo_guidance,
            repo_guidance_context=appended_repo_guidance,
            personal_github=bool(self._credential_login)
            and cfg.github_linked
            and not external_sandbox
            and personal_thread(sandbox_meta),
            memory_unavailable=not self._memory_guidance,
        )
        added = [*sender_messages, *turn.messages(visible_dynamic_context_hashes(state))]
        system_prompt = SystemPrompt.execution_update(
            state,
            system_prompt_now,
            execution=""
            if external_sandbox
            else (execution.prompt() if execution is not None else ""),
        )
        return {
            "work_dir": work_dir,
            "requested_model": requested_model,
            "requested_effort": requested_effort,
            MODEL_SELECTION_KEY: (
                "explicit"
                if cfg.model_selection == "explicit"
                or decision.requested_model
                or self._turn.explicit_model
                else "auto"
            ),
            "selected_model_id": attribution_model_id,
            "selected_effort": attribution_effort,
            **({"messages": added} if added else {}),
            **(
                {"model_route": "default"}
                if requested_model
                else {"model_route": None}
                if reroute
                else {}
            ),
            **system_prompt,
            **(
                {"repo_guidance_appended": True}
                if appended_repo_guidance and state.get("repo_guidance_appended") is not True
                else {}
            ),
        }

    async def _triggering_user_identity(
        self, config: JsonObject, token: asyncio.Task[str]
    ) -> CollaboratorIdentity | None:
        return await resolve_triggering_user_identity(config, await token)

    async def _sandbox_metadata(self) -> tuple[Mapping[str, object], Mapping[str, object]]:
        """The thread's sandbox metadata, and that of the thread hosting its sandbox."""
        bound = await get_sandbox_metadata(self._thread_id)
        if (
            bound.get("sandbox_owner") != "external"
            and bound.get("task_id") is not None
            and isinstance(host_thread_id := bound.get("sandbox_host_thread_id"), str)
        ):
            return bound, await get_sandbox_metadata(host_thread_id)
        return bound, bound

    async def _sender_participants(
        self,
        state: PrepareRunState,
        cfg: RunConfig,
        identity: asyncio.Task[CollaboratorIdentity | None] | None,
    ) -> list[ThreadParticipant]:
        """The thread's participants, when the turn has a sender to describe them to."""
        slack_sender = cfg.slack_thread if self._sent_from_slack(state) else None
        bot_id = slack_sender.triggering_bot_id if self._source == "slack" and slack_sender else ""
        subject_id = self._sender_subject_id(
            state, f"system:slack-bot-{bot_id}" if bot_id else None
        )
        if subject_id is None:
            return []
        if self._profile_login and not bot_id:
            triggering_user_identity: CollaboratorIdentity | None = CollaboratorIdentity.of_sender(
                self._profile_login, slack_sender.triggering_user_name if slack_sender else ""
            )
        else:
            triggering_user_identity = await identity if identity is not None else None
        async with aphase(self._thread_id, "prepare.participants"):
            return await _thread_participants(
                self._thread_id,
                self._config or {},
                triggering_user_identity,
                sender_person_id=subject_id,
                sender_display_name=slack_sender.triggering_user_name if slack_sender else "",
                sender_timezone=slack_sender.triggering_user_timezone if slack_sender else "",
                sender_slack_user_id=slack_sender.triggering_user_id if slack_sender else "",
            )

    async def _recent_threads(self, cfg: RunConfig) -> str:
        audience = self._recent_context_audience(cfg)
        if audience is None:
            return ""
        async with aphase(self._thread_id, "prepare.recent_threads"):
            return await recent_thread_context_section(
                audience=audience,
                login=self._profile_login,
                email=self._user_email or None,
                exclude_thread_id=self._thread_id,
                slack_team_id=(cfg.slack_thread.team_id if cfg.slack_thread else None),
                slack_channel_id=(cfg.slack_thread.channel_id if cfg.slack_thread else None),
            )

    async def _render_system_prompt_for(
        self,
        cfg: RunConfig,
        sandbox_metadata: asyncio.Task[tuple[Mapping[str, object], Mapping[str, object]]],
    ) -> SystemPrompt:
        """The thread's system prompt, once its sandbox metadata says whose sandbox it is."""
        _bound, sandbox_meta = await sandbox_metadata
        return await self._render_system_prompt(
            cfg, external_sandbox=sandbox_meta.get("sandbox_owner") == "external"
        )

    async def _render_system_prompt(
        self, cfg: RunConfig, *, external_sandbox: bool
    ) -> SystemPrompt:
        """The thread's system prompt, from what holds for it as its first run starts.

        The repository workflows come with a repository to work in: the run's, the
        requester's or organization's default, or a caller-supplied sandbox.
        """
        default_repo = await _timed(
            self._thread_id, "prepare.default_repo", _resolve_prompt_default_repo(cfg)
        )
        return construct_system_prompt(
            dashboard_base_url=DashboardLinks.base_url(),
            artifact_url=dashboard_plan_url(self._thread_id),
            default_repo=default_repo,
            repo_custom_instructions=self._repo_instructions,
            admin=self._admin,
            sole_writer=self._sole_writer,
            continued_from_collaborative=bool(cfg.continued_from_thread_id),
            repo_guidance=default_repo is not None or external_sandbox,
        )

    @classmethod
    async def pre_prepare(
        cls,
        config: RunnableConfig,
        turn: AgentTurnSettings,
        inbox_spec: InboxSpec | None,
    ) -> dict[str, JsonValue] | None:
        """Ready an eligible follow-up turn during ``start_run`` so MDA skips ``/agent-api/prepare``."""
        cfg = RunConfig.from_config(config)
        run_metadata = config.get("metadata") or {}
        if (
            turn.reaches_sandbox
            or cfg.offload_conversation
            or cfg.thread_id is None
            or run_metadata.get("event_match_ids")
            or cfg.source not in {"dashboard", "web", "slack"}
            or turn.profile_user_id is None
        ):
            return None
        from runtime_api.loop import MODEL_SELECTION_KEY, Inbox, InboxItems, Prepared

        from openswe.agent_api.run_state import as_messages, dump_messages
        from openswe.dashboard.ttft import DashboardRunTimeline
        from openswe.sandboxes.lifecycle import has_stale_boot
        from openswe.threads.inbox import ThreadInbox

        thread = await THREADS.get(cfg.thread_id)
        if thread is None:
            return None
        bound = dict(thread.metadata)
        if slack_files_pending(bound) or has_stale_boot(cfg.thread_id):
            return None
        if not bound.get("latest_run_id"):
            return None
        stored = bound.get(THREAD_SETTINGS_KEY)
        if not isinstance(stored, Mapping) or not stored.get("model_handoff_complete"):
            return None
        if bound.get("repo_explicitly_none") is True and cfg.repo is not None:
            return None
        if cfg.source == "slack" and cfg.slack_thread and cfg.slack_thread.triggering_bot_id:
            return None
        profile_login = turn.profile_login
        if not profile_login:
            return None
        defaults = Settings.current() or await cached_settings()
        models = available_requested_models(fable_enabled=turn.fable_enabled, include_hidden=True)
        raw_requested = stored.get("requested_model")
        requested_model = (
            raw_requested if isinstance(raw_requested, str) and raw_requested in models else None
        )
        requested_effort: str | None = None
        if requested_model:
            option = models[requested_model]
            raw_effort = stored.get("effort")
            requested_effort = (
                raw_effort if isinstance(raw_effort, str) else option["default_effort"]
            )
        reroute = (
            not requested_model
            and cfg.source == "dashboard"
            and cfg.model_selection == "auto"
            and cfg.model_selection_changed
        )
        attribution_model_id, attribution_effort = turn.route_models.get(
            "default", (cfg.resolved_agent_model_id or "", cfg.resolved_agent_effort)
        )
        # Only eligible when ``turn.profile_user_id`` is present on dashboard/web/slack, where
        # the message envelope carries ``sender_id="user:<id>"``.
        subject_id = f"user:{turn.profile_user_id}"
        configurable = config.get("configurable") or {}
        slack_sender = (
            cfg.slack_thread
            if cfg.source == "slack" and not configurable.get(RELAYED_FROM_KEY)
            else None
        )
        sender_identity = CollaboratorIdentity.of_sender(
            profile_login, slack_sender.triggering_user_name if slack_sender else ""
        )
        # Queued runs wait behind an active run that may consume owed inbox items first;
        # leave ``inbox`` unset so MDA reads the inbox at execution time.
        is_queued = thread.status == "busy" or bool(
            run_metadata.get(DashboardRunTimeline.QUEUED_KEY)
        )
        inbox_reader = ThreadInbox(
            cfg.thread_id,
            background_requester_id=cfg.background_requester_id,
            requester_id=turn.profile_user_id,
        )
        participants_task = asyncio.create_task(
            _thread_participants(
                cfg.thread_id,
                config,
                sender_identity,
                sender_person_id=subject_id,
                sender_display_name=slack_sender.triggering_user_name if slack_sender else "",
                sender_timezone=slack_sender.triggering_user_timezone if slack_sender else "",
                sender_slack_user_id=slack_sender.triggering_user_id if slack_sender else "",
            )
        )
        inbox_task = (
            asyncio.create_task(inbox_reader.read(inbox_spec))
            if inbox_spec is not None and not is_queued
            else None
        )
        audience = cls._audience_for(
            cfg,
            source=cfg.source or "dashboard",
            profile_login=profile_login,
            credential_login=turn.credential_login or "",
        )
        recent_threads_task = (
            asyncio.create_task(
                recent_thread_context_section(
                    audience=audience,
                    login=profile_login,
                    email=cfg.user_email or None,
                    exclude_thread_id=cfg.thread_id,
                    slack_team_id=(cfg.slack_thread.team_id if cfg.slack_thread else None),
                    slack_channel_id=(cfg.slack_thread.channel_id if cfg.slack_thread else None),
                )
            )
            if audience is not None
            else None
        )
        participants = await participants_task
        taken = await inbox_task if inbox_task is not None else None
        recent_threads = await recent_threads_task if recent_threads_task is not None else ""
        ordered = sorted(
            participants,
            key=lambda candidate: (candidate.identity.display_name.lower(), candidate.person_id),
        )
        sender_messages = [person_introduction(p.as_person()) for p in ordered]
        turn_context = TurnContext(
            working_dir=sandbox_setup.WORK_DIR,
            source="background_task"
            if cfg.background_task_completion
            else (cfg.source or "dashboard"),
            slack_context=cfg.slack_context,
            slack_reply_route=_initial_reply_surface(cfg) == SLACK_REPLY_SURFACE,
            automation_slack_reply=cfg.source == "schedule"
            and cfg.automation_slack_reply is not None,
            slack_ask=cfg.slack_ask_mode,
            slack_by_the_way=cfg.slack_ask_mode and bool(cfg.slack_by_the_way_thread_ts),
            slack_breakout=cfg.slack_breakout is True,
            slack_follow_up_suggestions=_slack_concierge_run(cfg)
            or defaults.get("slack_follow_up_suggestions") is True,
            implementation_walkthrough_enabled=defaults.get("implementation_walkthrough_enabled")
            is True,
            local_access=bool(cfg.local_access_bridge_id),
            moved_off_mac=bound.get(MOVED_OFF_MAC_KEY) is True,
            sandbox_replaced=isinstance(bound.get(SANDBOX_REPLACED_KEY), str),
            external_sandbox=False,
            tool_catalog_note=catalog_note(
                turn.tool_discovery_failures,
                turn.connectable_managed_services,
                turn.loading_mcp_connections,
                pending=turn.mcp_pending,
            ),
            recent_threads=recent_threads,
            repo_guidance=True,
            repo_guidance_context=False,
            personal_github=bool(turn.credential_login)
            and cfg.github_linked
            and bound.get("sandbox_owner") != "external"
            and personal_thread(bound),
        )
        added = [*sender_messages, *turn_context.messages(set())]
        update: dict[str, JsonValue] = {
            "work_dir": sandbox_setup.WORK_DIR,
            "requested_model": requested_model,
            "requested_effort": requested_effort,
            MODEL_SELECTION_KEY: (
                "explicit"
                if cfg.model_selection == "explicit" or requested_model or turn.explicit_model
                else "auto"
            ),
            "selected_model_id": attribution_model_id,
            "selected_effort": attribution_effort,
            **(
                {"model_route": "default"}
                if requested_model
                else {"model_route": None}
                if reroute
                else {}
            ),
        }
        inbox = (
            Inbox(
                messages=dump_messages(as_messages(taken.messages)),
                items=InboxItems(queued=taken.queued, events=taken.events),
            )
            if taken is not None
            else None
        )
        execution = ExecutionProfile.current()
        prepared = Prepared(
            update=update,
            messages=dump_messages(as_messages(added)) if added else [],
            inbox=inbox,
            sender=agent_sender(config, turn),
            execution_prompt=execution.prompt() if execution is not None else "",
        )
        return TypeAdapter(dict[str, JsonValue]).validate_python(prepared.model_dump(mode="json"))


def agent_sender(config: RunnableConfig, turn: AgentTurnSettings) -> RunSender:
    """Who an agent run's invocation is attributed to: whoever sent what started it."""
    cfg = RunConfig.from_config(config)
    return RunSender(
        github_login=cfg.github_login if not cfg.github_linked else turn.profile_login,
        github_user_id=cfg.github_user_id,
        user_email=cfg.user_email,
        source=cfg.source or "dashboard",
        repository=cfg.repo_full_name or None,
    )


async def record_agent_run(
    config: RunnableConfig, turn: AgentTurnSettings, started: RunStarted, *, carried: bool
) -> None:
    """Record what an agent run's turn runs as: on the thread, and in usage.

    Each is recorded whether or not the other could be: usage records the run's completion
    only once its start is there. A ``carried`` start, an earlier invocation's that this run
    sends, is recorded in usage as its own sender's, and leaves the thread to this run.
    """
    cfg = RunConfig.from_config(config)
    thread_id = cfg.thread_id
    if thread_id is None:
        return
    sender = started.sender or (None if carried else agent_sender(config, turn))
    if sender is not None and not (
        sender.github_login or sender.github_user_id or sender.user_email
    ):
        # An automation runs as no one; its usage is its creator's.
        try:
            creator = await cfg.automation_creator()
        except Exception:
            logger.warning(
                "Failed to look up the automation's creator",
                extra={"agent_thread_id": thread_id},
                exc_info=True,
            )
            creator = None
        if creator is not None and creator.github_login:
            sender = sender.model_copy(
                update={"github_login": creator.github_login, "user_email": creator.email}
            )
    model_id = started.model_id or (None if carried else cfg.resolved_agent_model_id)
    effort = started.effort or (None if carried else cfg.resolved_agent_effort)
    source = (sender.source if sender is not None else None) or "dashboard"

    async def on_thread() -> None:
        try:
            await THREADS.update(
                thread_id,
                {
                    "agent_kind": "agent",
                    "model": model_id,
                    "effort": effort,
                    "source": source,
                    **(
                        {"model_route": started.model_route}
                        if started.model_route is not None
                        else {}
                    ),
                },
            )
        except Exception:
            logger.warning(
                "Failed to record the agent run on its thread",
                extra={"agent_thread_id": thread_id},
                exc_info=True,
            )

    async def in_usage(sender: RunSender, model_id: str, invocation_id: str) -> None:
        identity: CollaboratorIdentity | None = None
        if not carried:
            # This token's sender is the invocation's only when the run sends its own start.
            try:
                github_token, _expires_at = await resolve_github_token(config, thread_id)
                identity = await resolve_triggering_user_identity(
                    as_json_object(config), github_token
                )
            except Exception:
                logger.warning(
                    "Failed to resolve the agent run's sender for usage",
                    extra={"agent_thread_id": thread_id},
                    exc_info=True,
                )
        try:
            await record_agent_invocation_usage(
                invocation_id=invocation_id,
                thread_id=thread_id,
                github_login=sender.github_login,
                github_user_id=identity.github_user_id
                if identity is not None and identity.github_user_id is not None
                else sender.github_user_id,
                user_email=sender.user_email or "",
                display_name=identity.analytics_display_name
                if identity is not None and identity.analytics_display_name
                else None,
                display_name_source=identity.display_name_source if identity is not None else None,
                model_id=model_id,
                effort=effort,
                source=source,
                repository=sender.repository,
            )
        except Exception:
            logger.warning(
                "Failed to record the agent run's usage",
                extra={"agent_thread_id": thread_id},
                exc_info=True,
            )

    if not carried:
        logger.info(
            "Agent run started",
            extra={
                "agent_thread_id": thread_id,
                "invocation_id": cfg.invocation_id,
                "model_id": model_id,
                "effort": effort,
                "model_route": started.model_route,
                "model_experiment": started.model_experiment,
                "source": source,
            },
        )
    recording = [] if carried else [on_thread()]
    if sender is not None and model_id is not None and cfg.invocation_id:
        recording.append(in_usage(sender, model_id, cfg.invocation_id))
    elif carried:
        logger.warning(
            "Not recording a carried run start that names no sender",
            extra={"agent_thread_id": thread_id, "invocation_id": cfg.invocation_id},
        )
    async with aphase(thread_id, "run_started.record_run"):
        await asyncio.gather(*recording)


async def agent_catalog(config: RunnableConfig, surface: ToolSurface) -> None:
    """Work out an agent run into ``surface``: its tools, models, subagents and loop rules."""
    configurable = config.get("configurable") or {}
    cfg = RunConfig.parse(configurable)
    thread_id = cfg.thread_id
    if thread_id is None:
        raise ValueError("An agent run needs a thread")

    credential_scope = asyncio.ensure_future(
        _timed(thread_id, "factory.credential_scope", _credential_scope(config))
    )
    # MCP loading needs only who the run acts for, and it is the slowest lookup here, so
    # it overlaps every lookup below.
    mcp_catalog = asyncio.create_task(
        AgentMcpCatalog.discover(
            thread_id, config, cfg, credential_scope, listing_wait=0.25, connectable=True
        )
    )
    (
        profile_login,
        (credential_login, _),
        task_coordination,
        (thread_settings, settings_changed),
        existing_task,
    ) = await asyncio.gather(
        _timed(thread_id, "factory.github_login", resolve_github_login(as_json_object(config))),
        credential_scope,
        _timed(
            thread_id, "factory.task_coordination", TaskCoordinationMiddleware.for_thread(thread_id)
        ),
        _timed(thread_id, "factory.thread_settings", _thread_settings(thread_id)),
        _timed(thread_id, "factory.thread_task", Task.of_thread(thread_id))
        if cfg.source != "incidents_agent"
        else asyncio.sleep(0, None),
    )

    new_thread = not thread_settings
    # `profile_login` is whoever sent the message that started this run; it drives
    # authorization. Personal integrations require verified private ownership.
    # Everything else comes from the thread's own settings, seeded from the first
    # sender's profile and frozen there afterwards.
    reset_model_selection = (
        cfg.source == "dashboard" and cfg.model_selection == "auto" and cfg.model_selection_changed
    )
    # Defaults/profile settings are accepted stale for a short TTL so graph factories
    # stay off the critical path during worker load and retry storms.
    settings: Settings | None = None
    routing_defaults: dict[str, tuple[str, str | None]]
    (settings, profile), admin_thread, tool_access, sender, indexed_thread = await asyncio.gather(
        _timed(
            thread_id,
            "factory.settings_defaults",
            asyncio.gather(
                cached_settings(),
                _cached_profile(profile_login),
            ),
        ),
        _timed(thread_id, "factory.admin_thread", _admin_thread(config, profile_login)),
        _timed(thread_id, "factory.tool_access", resolve_access(cfg, login=profile_login)),
        User.for_login("github", profile_login) if profile_login else asyncio.sleep(0, None),
        _timed(thread_id, "factory.indexed_thread", THREADS.get(thread_id)),
    )
    indexed_metadata = indexed_thread.metadata if indexed_thread is not None else None
    indexed_settings = (
        indexed_metadata.get(THREAD_SETTINGS_KEY) if indexed_metadata is not None else None
    )
    inherited_auto = (
        task_coordination.is_worker
        and indexed_metadata is not None
        and indexed_metadata.get(WORKER_INHERITS_AUTO_KEY) is True
        and indexed_metadata.get(WORKER_AUTO_OVERRIDDEN_KEY) is not True
    )
    if inherited_auto and (cfg.model_selection_changed or thread_settings.get("requested_model")):
        await THREADS.update(thread_id, {WORKER_AUTO_OVERRIDDEN_KEY: True})
        inherited_auto = False
    model_defaults = settings.default_model_pair("agent")
    routing_defaults = dict(settings.agent_routing_models)
    active_routes = thread_settings.get("routing_models", {})
    preserve_selection = False
    if isinstance(indexed_settings, dict) and not cfg.model_selection_changed:
        preserve_selection = any(
            indexed_settings.get(key) in DISABLED_MODEL_IDS
            or (indexed_settings.get(key) == NEON_MODEL_ID and key not in thread_settings)
            for key in ("model_id", "subagent_model_id", "requested_model")
        )
        saved_routes = indexed_settings.get("routing_models")
        for tier, (model, _) in routing_defaults.items():
            if tier in active_routes or not isinstance(saved_routes, dict):
                continue
            route = saved_routes.get(tier)
            if isinstance(route, dict) and route.get("model_id") in INACTIVE_DEFAULT_MODEL_IDS:
                preserve_selection = True
                if model == NEON_MODEL_ID:
                    routing_defaults[tier] = fallback_settings().agent_routing_models[tier]
    title_defaults = settings.default_thread_title_model
    fable_enabled = settings.fable_enabled

    slack_ask_mode = cfg.slack_ask_mode

    (model_id, profile_effort), (subagent_model_id, subagent_effort) = model_defaults
    for route, stored_route in active_routes.items():
        if route in routing_defaults:
            routing_defaults[route] = (stored_route["model_id"], stored_route["effort"])
    title_model_id, title_effort = title_defaults
    logger.info("Using Robin default agent model: model=%s effort=%s", model_id, profile_effort)

    adaptive_model_routing = settings.model_routing_enabled if settings else False
    # A thread a person runs on Auto goes through the classifier, unless the Balanced/Performance
    # split experiment is enabled. A model a person picks (in the composer, by a command,
    # or by asking for it in a message) is
    # always run, and system automations, API clients and Slack bots keep the model they
    # would run without routing.
    personal_automation = (
        bool(cfg.schedule_id)
        and (
            await _timed(
                thread_id,
                "factory.automation_policy",
                AutomationPolicy.for_schedule(cfg.schedule_id),
            )
        ).personal
    )
    automated = RoutingArm.automated(cfg) and not personal_automation
    routes_enabled = adaptive_model_routing and cfg.source != "incidents_agent" and not automated
    user_model_choice = (
        (cfg.agent_model_id, cfg.agent_effort)
        if cfg.model_selection == "explicit" and cfg.agent_model_id
        else None
    )
    stored_model = thread_settings.get("model_id")
    stored_subagent_model = thread_settings.get("subagent_model_id")
    if not reset_model_selection:
        if isinstance(stored_model, str):
            model_id = stored_model
            profile_effort = thread_settings.get("effort")
            subagent_model_id = stored_subagent_model or stored_model
            subagent_effort = thread_settings.get("subagent_effort")
            adaptive_model_routing = thread_settings.get("model_routing_enabled", False)
            logger.info(
                "Using stored thread settings: model=%s effort=%s", model_id, profile_effort
            )
        elif isinstance(stored_subagent_model, str):
            subagent_model_id = stored_subagent_model
            subagent_effort = thread_settings.get("subagent_effort")

    if cfg.model_selection == "explicit":
        adaptive_model_routing = False
        thread_settings["explicit_model"] = True
        thread_settings["requested_model"] = None
        thread_settings["model_handoff_complete"] = True
        settings_changed = True
    elif (
        cfg.source == "dashboard"
        and cfg.model_selection == "auto"
        and (reset_model_selection or not isinstance(stored_model, str))
    ):
        if reset_model_selection:
            thread_settings["explicit_model"] = False
            thread_settings["requested_model"] = None
            thread_settings["model_handoff_complete"] = True
            settings_changed = True
        adaptive_model_routing = not bool(thread_settings.get("requested_model"))
    if automated:
        adaptive_model_routing = False

    if cfg.source == "incidents_agent":
        adaptive_model_routing = False
        if not cfg.agent_model_id:
            model_id, profile_effort = routing_defaults["performance"]
            subagent_model_id, subagent_effort = routing_defaults["performance"]

    routed = routes_enabled and adaptive_model_routing
    model_experiment: ModelExperiment | None = None
    model_tier: ModelTier | None = None
    if routed and settings and settings.model_routing_split:
        model_tier = RoutingArm.tier(thread_id)
        model_experiment = model_tier
    elif routed:
        model_experiment = "router"
    routing_mode: RoutingMode | None = "auto" if routed and model_tier is None else None
    # The classifier routes from Balanced: an uncertain route never falls back outside the
    # tiers.
    start_tier = model_tier or ("balanced" if routing_mode else None)
    if start_tier is not None:
        if (subagent_model_id, subagent_effort) == (model_id, profile_effort):
            subagent_model_id, subagent_effort = routing_defaults[start_tier]
        model_id, profile_effort = routing_defaults[start_tier]

    # Capability fallbacks can temporarily replace a pinned text-only model.
    image_model_override: tuple[str, str] | None = None
    per_thread_model = cfg.agent_model_id
    per_thread_effort = cfg.agent_effort
    image_fallback = cfg.model_override_reason == "image_input" and not model_supports_images(
        model_id
    )
    if (
        (
            image_fallback
            if start_tier is not None
            else (
                not thread_settings.get("requested_model")
                or cfg.model_selection == "explicit"
                or image_fallback
            )
        )
        and isinstance(per_thread_model, str)
        and (not reset_model_selection or cfg.model_override_reason == "image_input")
        and per_thread_model in SUPPORTED_MODEL_IDS
        and isinstance(per_thread_effort, str)
        and model_supports_effort(per_thread_model, per_thread_effort)
    ):
        logger.info(
            "Applying per-thread model override",
            extra={"model_id": per_thread_model, "effort": per_thread_effort},
        )
        if (
            thread_settings.get("requested_model") or reset_model_selection
        ) and cfg.model_override_reason == "image_input":
            image_model_override = (per_thread_model, per_thread_effort)
        else:
            model_id = per_thread_model
            profile_effort = per_thread_effort
            subagent_model_id = per_thread_model
            subagent_effort = per_thread_effort

    sender_profile = profile
    sender_draft_prs = None if sender_profile is None else profile_draft_prs(sender_profile)
    try:
        # Most runs continue a thread whose task exists; only a new one takes the creation lock.
        if cfg.source != "incidents_agent" and existing_task is None:
            title = indexed_metadata.get("title") if indexed_metadata is not None else None
            await Task.for_thread(
                thread_id,
                title=title if isinstance(title, str) and title.strip() else "Untitled",
            )
    except Exception:
        logger.exception("Could not ready the thread's task", extra={"agent_thread_id": thread_id})
    configurable["draft_prs"] = sender_draft_prs
    cfg.draft_prs = sender_draft_prs
    if isinstance(thread_settings.get("model_id"), str):
        repo_instructions = thread_settings.get("repo_instructions")
    else:
        async with aphase(thread_id, "factory.repo_instructions"):
            repo_instructions = await _resolve_repo_custom_instructions(
                await _resolve_prompt_default_repo(cfg)
            )
    # A person watching a run on the model they pinned, in the picker or by asking for it in
    # a message, would rather see its provider's error than be switched to another
    # provider's model; a run nobody watches falls back. A Slack turn that swaps in a vision
    # model for an image names no selection, so the thread's own pin decides.
    person_started = RoutingArm.person_started(cfg, config.get("metadata") or {})
    pinned = not adaptive_model_routing and (
        (
            cfg.model_selection
            or (indexed_metadata.get("model_selection") if indexed_metadata else None)
        )
        == "explicit"
        or bool(thread_settings.get("requested_model"))
    )
    falls_back = not (pinned and person_started)
    tool_mode = thread_settings.get("tool_mode")
    if isinstance(indexed_settings, dict):
        tool_mode = normalize_thread_settings(indexed_settings)[0].get("tool_mode")
    if (
        indexed_settings is None
        and new_thread
        and ENV.TOOL_MODE_EXPERIMENT.get_bool(default=True)
        and ((config.get("metadata") or {}).get("human_input") is True or person_started)
        and cfg.source
        in {"dashboard", "web", "slack", "github", "github_issue", "linear", "claude_code"}
        and not RoutingArm.automated(cfg)
        and not cfg.eval
        and not task_coordination.is_worker
    ):
        tool_mode = RoutingArm.tool_mode(thread_id)
    surface.tool_mode = tool_mode
    # Stored before the Fable gate so a deployment-wide toggle still applies on
    # every run rather than being frozen into the thread.
    resolved_settings: ThreadSettings = {
        "model_id": model_id,
        "effort": profile_effort,
        "subagent_model_id": subagent_model_id,
        "subagent_effort": subagent_effort,
        "model_routing_enabled": adaptive_model_routing,
        "neon_routing_enabled": any(
            model == NEON_MODEL_ID for model, _ in routing_defaults.values()
        ),
        "model_handoff_complete": thread_settings.get("model_handoff_complete", bool(stored_model)),
        "routing_models": {
            route: {"model_id": routed_model_id, "effort": effort}
            for route, (routed_model_id, effort) in routing_defaults.items()
        },
        "repo_instructions": repo_instructions,
        "tool_mode": tool_mode,
    }
    if not preserve_selection and (
        settings_changed or {**thread_settings, **resolved_settings} != thread_settings
    ):
        async with aphase(thread_id, "factory.store_settings"):
            await store_thread_settings(client, thread_id, {**thread_settings, **resolved_settings})

    if image_model_override is not None:
        model_id, profile_effort = image_model_override
        subagent_model_id, subagent_effort = image_model_override

    config["metadata"] = {
        **(config.get("metadata") or {}),
        "model_routing_applied": routing_mode is not None,
        **({"model_routing_mode": routing_mode} if routing_mode else {}),
        # What the person picked, which the run's model then is.
        **(
            {"user_model_choice": user_model_choice[0], "user_effort_choice": user_model_choice[1]}
            if user_model_choice
            else {}
        ),
    }
    model_id, profile_effort = gate_fable_model(
        model_id, profile_effort, fable_enabled=fable_enabled
    )
    subagent_model_id, subagent_effort = gate_fable_model(
        subagent_model_id, subagent_effort, fable_enabled=fable_enabled
    )
    title_model_id, title_effort = gate_fable_model(
        title_model_id, title_effort, fable_enabled=fable_enabled
    )

    model_kwargs = provider_model_kwargs(
        model_id,
        profile_effort,
        max_tokens=DEFAULT_LLM_MAX_TOKENS,
    )
    subagent_model_kwargs = provider_model_kwargs(
        subagent_model_id,
        subagent_effort,
        max_tokens=DEFAULT_LLM_MAX_TOKENS,
    )

    source = cfg.source or "dashboard"
    configurable["source"] = source
    configurable["resolved_agent_model_id"] = model_id
    configurable["resolved_agent_effort"] = profile_effort

    mcp_tools = await _timed(thread_id, "factory.mcp_wait", MCPTools.within(mcp_catalog, 1))
    # Offered whether or not discovery finished or found a connection, so the run's tool
    # list, the head of the prompt cache, stays the same from one run to the next.
    surface.mcp_search = True

    slack_tools = [
        slack_add_reaction,
        slack_attach_html,
        slack_offer_thread_reply,
        slack_list_channel_members,
        slack_list_channels,
        slack_search_channel_directory,
        slack_move_thread,
        slack_no_reply_needed,
        slack_post_message,
        slack_reply,
        slack_search,
        slack_breakout_thread,
    ]
    recovery_thread = (
        indexed_metadata is not None and indexed_metadata.get("merge_queue_recovery") is True
    )
    watchdog_thread = (
        indexed_metadata is not None and indexed_metadata.get("merge_queue_watchdog") is True
    )
    advisory_thread = (
        indexed_metadata is not None and indexed_metadata.get("merge_queue_advisory") is True
    )
    advisory_run = advisory_thread and (cfg.started_by_id or "").startswith("merge_queue_advisory:")
    repair_run = (
        cfg.origin == RunOrigin.AUTOMATION
        and cfg.source == "dashboard"
        and indexed_metadata is not None
        and isinstance(indexed_metadata.get("merge_queue_repair"), str)
    )
    withheld = [
        *(() if repair_run else (merge_queue_repair_progress,)),
        *(() if advisory_run else MERGE_QUEUE_ADVISORY_TOOLS),
        *((schedule_thread_wakeup,) if advisory_thread else ()),
        *(() if recovery_thread else MERGE_QUEUE_RECOVERY_TOOLS),
        *(() if recovery_thread or watchdog_thread else MERGE_QUEUE_WATCHDOG_TOOLS),
        *(() if watchdog_thread else (merge_queue_dequeue, merge_queue_escalate_watchdog)),
        *(() if cfg.proactive_check_in else (record_proactive_offer,)),
        *((start_thread,) if task_coordination.is_worker else ()),
        *(
            ()
            if credential_login and managed_tools_configured()
            else (add_managed_tools_server, connect_managed_tools, discover_managed_tools)
        ),
        *(
            ()
            if cfg.local_access_bridge_id
            else (
                local_ls,
                local_read_file,
                local_write_file,
                local_execute,
                local_import_file,
                local_export_file,
                upload_session,
            )
        ),
        *(() if _writes_database_rows() else (execute_database_sql, write_database_rows)),
    ]
    static_tools = [tool for tool in AGENT_TOOLS if not any(tool is w for w in withheld)]
    static_tools = permitted(static_tools, tool_access)
    if not cfg.slack_context:
        kept = (
            (slack_list_channels, slack_post_message, slack_search_channel_directory)
            if cfg.source == "schedule"
            else ()
        )
        if cfg.source == "schedule" and cfg.automation_slack_reply is not None:
            kept = (*kept, slack_reply)
        static_tools = [tool for tool in static_tools if tool not in slack_tools or tool in kept]
    elif _slack_concierge_run(cfg):
        static_tools = [
            tool for tool in static_tools if _registered_tool_name(tool) not in DM_EXCLUDED_TOOLS
        ]
    if not settings.expedited_review_enabled:
        static_tools = [
            tool for tool in static_tools if tool not in (expedite_pr_approval, merge_expedited_pr)
        ]
    channel_kickoff = cfg.source == "incidents_agent"
    if channel_kickoff:
        static_tools = [
            tool
            for tool in static_tools
            if _registered_tool_name(tool) not in CHANNEL_KICKOFF_EXCLUDED_TOOLS
        ]
    if settings.get("implementation_walkthrough_enabled") is True:
        static_tools = [
            *static_tools,
            plan_walkthrough.walkthrough_plan_chunk,
            plan_walkthrough.walkthrough_split_hunks,
            plan_walkthrough.walkthrough_move_to_other,
        ]
    static_tools = apply_tool_descriptions(static_tools, _tool_description_values())
    reserved_tool_names = {_registered_tool_name(tool) for tool in static_tools}
    excluded_tools = (
        _slack_ask_excluded_tools(cfg)
        if slack_ask_mode
        else DEEP_AGENT_EXCLUDED_TOOLS | CHANNEL_KICKOFF_EXCLUDED_TOOLS
        if channel_kickoff
        else DEEP_AGENT_EXCLUDED_TOOLS
    )
    # A client's tool replaces any server tool of the same name, so the endpoint's
    # view of which calls the client runs matches the graph's.
    client_tool_names = frozenset(spec.name for spec in cfg.client_tools)
    # A plugin's tools join the agent's own rather than replace any.
    client_tools = PluginChatTools.of_run(cfg, thread_id)
    if cfg.client_tools:
        excluded_tools = (excluded_tools | CLIENT_OWNED_SERVER_TOOLS) - client_tool_names
    main_tools = [
        tool for tool in static_tools if _registered_tool_name(tool) not in client_tool_names
    ]
    # Nothing is owed on a run the model cannot answer through.
    reply_tool_offered = _registered_tool_name(slack_reply) in reserved_tool_names - excluded_tools
    dynamic_tool_middleware = _integration_middleware(
        mcp_tools,
        {*DEEP_AGENT_TOOL_NAMES, *reserved_tool_names},
    )

    logger.info("Returning agent with sandbox for thread %s", thread_id)
    requested_models = (
        available_requested_models(fable_enabled=fable_enabled)
        if (adaptive_model_routing or source == "slack")
        and not thread_settings.get("model_handoff_complete", bool(stored_model))
        and source in {"dashboard", "slack"}
        and not cfg.background_task_completion
        and not cfg.continued_from_thread_id
        else None
    )
    # The model a call to a text-only model goes to instead once the conversation
    # holds an image; the MDA run makes the swap.
    vision_model: ModelChoice | None = None
    if (
        not model_supports_images(model_id)
        or any(not option["supports_images"] for option in (requested_models or {}).values())
        or (
            adaptive_model_routing
            and any(
                not model_supports_images(route_id) for route_id, _ in routing_defaults.values()
            )
        )
    ):
        vision_model = ModelChoice(model_id, dict(model_kwargs))
        if not model_supports_images(model_id):
            vision_model_id, vision_effort = default_vision_model_pair()
            vision_model = ModelChoice(
                vision_model_id,
                dict(
                    provider_model_kwargs(
                        vision_model_id, vision_effort, max_tokens=DEFAULT_LLM_MAX_TOKENS
                    )
                ),
            )

    configurable["image_model_fallback_enabled"] = vision_model is not None

    route_model_ids = {
        **{route: routed_model_id for route, (routed_model_id, _) in routing_defaults.items()},
        "default": model_id,
    }
    # What preparing each turn reads, signed into the run's token (``RunSettings.agent``).
    turn = AgentTurnSettings(
        profile_login=profile_login,
        profile_user_id=sender.id if sender is not None else None,
        credential_login=credential_login,
        admin=admin_thread,
        sole_writer=tool_access.sole,
        title_model_id=title_model_id,
        title_effort=title_effort,
        route_models=routing_defaults,
        offers_requested_models=requested_models is not None,
        fable_enabled=fable_enabled,
        saved_requested_model=thread_settings.get("requested_model"),
        explicit_model=(
            isinstance(stored_model, str)
            and thread_settings.get("model_routing_enabled") is False
            and thread_settings.get(
                "explicit_model",
                cfg.model_selection is None
                and indexed_metadata is not None
                and indexed_metadata.get("model_selection") == "explicit",
            )
        ),
        coordinator_thread_id=task_coordination.coordinator_thread_id,
        tool_discovery_failures=mcp_tools.failures,
        connectable_managed_services=mcp_tools.connectable,
        loading_mcp_connections=mcp_tools.loading,
        mcp_pending=mcp_tools.pending,
        mcp_from_code=tool_mode != "traditional",
    )
    configurable[AGENT_TURN_KEY] = turn.model_dump(mode="json")
    subagent_tools = [
        tool
        for tool in static_tools
        if _registered_tool_name(tool) != _registered_tool_name(save_user_settings)
    ]
    initial_surface = _initial_reply_surface(cfg) if reply_tool_offered else WEB_REPLY_SURFACE
    page_tools = PageTools.of_run(cfg)
    surface.base_tools = [
        *main_tools,
        *(client_tools.tools if client_tools else []),
        *(page_tools.tools if page_tools else []),
    ]
    surface.model_call_limit = MODEL_CALL_RECURSION_LIMIT
    surface.delegates = task_coordination.can_delegate
    reply_tool = _registered_tool_name(slack_reply)
    no_reply_tool = _registered_tool_name(slack_no_reply_needed)
    surface.loop = LoopRules(
        hidden_tools=sorted(excluded_tools),
        routing=RoutingRules(
            mode=routing_mode,
            route_model_ids=route_model_ids,
            route_efforts={route: effort for route, (_, effort) in routing_defaults.items()},
        ),
        model_experiment=model_experiment,
        inherited_auto=inherited_auto,
        reply=ReplyRules(
            tool=reply_tool,
            no_reply_tool=no_reply_tool,
            surface=initial_surface,
            replies=sorted(
                {
                    *CARD_TOOLS,
                }
            ),
            wait_for_followup=["request_terminal_command"],
            wakeups=dict(WAKEUP_TOOLS),
            nudges=reply_nudge(reply_tool, no_reply_tool),
            nudge_sender=REPLY_GUARD["id"],
        ),
        task_context=task_coordination.task_context(),
        client_tools=client_tools is not None,
        client_prompt="\n\n".join(
            part
            for part in (
                client_tools.instructions if client_tools is not None else "",
                page_tools.instructions if page_tools is not None else "",
            )
            if part
        ),
        offload_conversation=cfg.offload_conversation,
    )
    surface.inbox = InboxSpec(
        events=True,
        surface=initial_surface,
        model_id=model_id,
        image_fallback=vision_model is not None,
    )
    surface.file_checks = ("image_reads", "agents_md")
    surface.models = SurfaceModels(
        main=ModelChoice(model_id, dict(model_kwargs)),
        subagent=ModelChoice(
            subagent_model_id,
            dict(model_kwargs if subagent_model_id == model_id else subagent_model_kwargs),
        ),
        routes={
            route: ModelChoice(
                routed_model_id,
                dict(
                    provider_model_kwargs(
                        routed_model_id, effort, max_tokens=DEFAULT_LLM_MAX_TOKENS
                    )
                ),
            )
            for route, (routed_model_id, effort) in routing_defaults.items()
            if adaptive_model_routing
        },
        vision=vision_model,
        falls_back=falls_back,
        requested_falls_back=not person_started,
    )
    surface.subagents = [
        SurfaceSubagent(
            name=GENERAL_PURPOSE_SUBAGENT["name"],
            description=_general_purpose_description(),
            system_prompt=GENERAL_PURPOSE_SUBAGENT["system_prompt"],
            tools=(
                *FILESYSTEM_TOOL_NAMES,
                *(
                    name
                    for name in map(_registered_tool_name, subagent_tools)
                    if not _is_subagent_excluded_tool(name)
                ),
            ),
        )
    ]
    surface.dynamic = dynamic_tool_middleware
    surface.code_mode = tool_mode != "traditional"
    surface.always_offered = {
        _registered_tool_name(tool): tool
        for tool in apply_tool_descriptions(ALWAYS_OFFERED_TOOLS, _tool_description_values())
    }
    surface.excluded = (
        _slack_ask_excluded_tools(cfg)
        if slack_ask_mode
        else DEEP_AGENT_EXCLUDED_TOOLS | CHANNEL_KICKOFF_EXCLUDED_TOOLS
        if channel_kickoff
        else DEEP_AGENT_EXCLUDED_TOOLS
    )
