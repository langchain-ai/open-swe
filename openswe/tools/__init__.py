import sys
from types import ModuleType
from typing import TYPE_CHECKING, Any

_TOOL_MODULES = {
    "list_projects": ".projects",
    "create_project": ".projects",
    "update_project": ".projects",
    "share_project": ".projects",
    "unshare_project": ".projects",
    "move_thread_to_project": ".projects",
    "add_finding": ".add_finding",
    "add_managed_tools_server": ".add_managed_tools_server",
    "assign_human_reviewer": ".request_human_review",
    "auto_assign_human_reviewer": ".request_human_review",
    "background_execute": ".background_execute",
    "background_task": ".background_task",
    "connect_managed_tools": ".connect_managed_tools",
    "create_automation": ".automations",
    "create_sandbox_file_download_url": ".create_sandbox_file_download_url",
    "delete_automation": ".automations",
    "discover_managed_tools": ".discover_managed_tools",
    "dismiss_human_review_request": ".request_human_review",
    "expedite_pr_approval": ".expedite_pr_approval",
    "expose_port": ".expose_port",
    "fetch_review_diff": ".fetch_review_diff",
    "fetch_url": ".fetch_url",
    "get_human_review_status": ".request_human_review",
    "get_thread": ".threads",
    "http_request": ".http_request",
    "list_automations": ".automations",
    "list_event_types": ".listen_events",
    "listen_events": ".listen_events",
    "monitor": ".monitor",
    "list_findings": ".list_findings",
    "list_review_findings": ".list_review_findings",
    "link_pull_request": ".open_pull_request",
    "list_threads": ".threads",
    "manage_baby_sit": ".manage_baby_sit",
    "switch_to_performance_model": ".switch_to_performance_model",
    "manage_thread": ".threads",
    "reorder_thread_pins": ".threads",
    "reorder_sidebar_threads": ".threads",
    "merge_expedited_pr": ".merge_expedited_pr",
    "open_pull_request": ".open_pull_request",
    "output_iframe": ".output_iframe",
    "publish_review": ".publish_review",
    "execute_database_sql": ".repair_data",
    "write_database_rows": ".repair_data",
    "read_only_sql": ".read_only_sql",
    "read_user_settings": ".read_user_settings",
    "read_settings": ".settings",
    "patch_settings": ".settings",
    "read_usage": ".usage",
    "record_dictation_transcript": ".record_dictation_transcript",
    "record_human_input": ".record_human_input",
    "report_platform_issue": ".report_platform_issue",
    "upload_session": ".upload_session",
    "request_human_review": ".request_human_review",
    "request_pr_review": "openswe.slack.tools.request_pr_review",
    "request_rollout_check": ".request_rollout_check",
    "request_terminal_command": ".request_terminal_command",
    "recheck_pr_approval": ".recheck_pr_approval",
    "reply_to_finding_thread": ".reply_to_finding_thread",
    "resolve_finding_thread": ".resolve_finding_thread",
    "delete_organization_skill": ".organization_skills",
    "save_organization_skill": ".organization_skills",
    "preview_app": ".apps",
    "save_app_document": ".review_apps",
    "publish_app": ".apps",
    "publish_artifact": ".publish_artifact",
    "save_user_instructions": ".save_user_instructions",
    "save_user_settings": ".save_user_settings",
    "accept_proactive_offer": ".proactivity",
    "record_proactive_offer": ".proactivity",
    "save_user_skill": ".user_skills",
    "delete_user_skill": ".user_skills",
    "schedule_thread_wakeup": ".schedule_thread_wakeup",
    "search_pull_requests": ".search_pull_requests",
    "snapshotctl": ".snapshotctl",
    "list_integration_bindings": "openswe.routing.tools",
    "bind_repository": "openswe.routing.tools",
    "unbind_repository": "openswe.routing.tools",
    "bind_slack_channel": "openswe.routing.tools",
    "unbind_slack_channel": "openswe.routing.tools",
    "bind_slack_channel_prefix": "openswe.routing.tools",
    "unbind_slack_channel_prefix": "openswe.routing.tools",
    "send_announcement": ".send_announcement",
    "start_thread": ".threads",
    "slack_add_reaction": "openswe.slack.tools.add_reaction",
    "slack_attach_html": "openswe.slack.tools.attach_html",
    "slack_offer_thread_reply": "openswe.slack.tools.offer_thread_reply",
    "slack_list_channel_members": "openswe.slack.tools.channels",
    "slack_list_channels": "openswe.slack.tools.channels",
    "slack_search_channel_directory": "openswe.slack.tools.channels",
    "slack_move_thread": "openswe.slack.tools.move_thread",
    "slack_no_reply_needed": "openswe.slack.tools.no_reply_needed",
    "slack_post_message": "openswe.slack.tools.channels",
    "slack_read_channel_messages": "openswe.slack.tools.read_channel_messages",
    "slack_read_thread_messages": "openswe.slack.tools.read_thread_messages",
    "slack_reply": "openswe.slack.tools.reply",
    "slack_search": "openswe.slack.tools.search",
    "slack_breakout_thread": "openswe.slack.tools.start_new_thread",
    "submit_thread_feedback": ".submit_thread_feedback",
    "trigger_automation": ".automations",
    "update_automation": ".automations",
    "update_finding": ".update_finding",
    "transcribe_audio": ".transcribe_audio",
}

__all__ = [
    "add_finding",
    "add_managed_tools_server",
    "assign_human_reviewer",
    "auto_assign_human_reviewer",
    "background_execute",
    "background_task",
    "connect_managed_tools",
    "create_automation",
    "create_sandbox_file_download_url",
    "delete_automation",
    "discover_managed_tools",
    "dismiss_human_review_request",
    "expedite_pr_approval",
    "expose_port",
    "fetch_review_diff",
    "fetch_url",
    "get_human_review_status",
    "get_thread",
    "http_request",
    "list_automations",
    "list_event_types",
    "listen_events",
    "monitor",
    "list_findings",
    "list_review_findings",
    "link_pull_request",
    "list_threads",
    "manage_baby_sit",
    "switch_to_performance_model",
    "manage_thread",
    "reorder_thread_pins",
    "reorder_sidebar_threads",
    "merge_expedited_pr",
    "open_pull_request",
    "output_iframe",
    "publish_review",
    "execute_database_sql",
    "write_database_rows",
    "read_only_sql",
    "read_user_settings",
    "read_settings",
    "patch_settings",
    "read_usage",
    "record_dictation_transcript",
    "record_human_input",
    "report_platform_issue",
    "upload_session",
    "request_human_review",
    "request_pr_review",
    "request_rollout_check",
    "request_terminal_command",
    "recheck_pr_approval",
    "reply_to_finding_thread",
    "resolve_finding_thread",
    "save_organization_skill",
    "delete_organization_skill",
    "preview_app",
    "save_app_document",
    "publish_app",
    "publish_artifact",
    "save_user_instructions",
    "save_user_settings",
    "accept_proactive_offer",
    "record_proactive_offer",
    "list_projects",
    "create_project",
    "update_project",
    "share_project",
    "unshare_project",
    "move_thread_to_project",
    "save_user_skill",
    "delete_user_skill",
    "schedule_thread_wakeup",
    "search_pull_requests",
    "snapshotctl",
    "list_integration_bindings",
    "bind_repository",
    "unbind_repository",
    "bind_slack_channel",
    "unbind_slack_channel",
    "bind_slack_channel_prefix",
    "unbind_slack_channel_prefix",
    "send_announcement",
    "start_thread",
    "slack_add_reaction",
    "slack_attach_html",
    "slack_offer_thread_reply",
    "slack_list_channel_members",
    "slack_list_channels",
    "slack_search_channel_directory",
    "slack_move_thread",
    "slack_no_reply_needed",
    "slack_post_message",
    "slack_read_channel_messages",
    "slack_read_thread_messages",
    "slack_reply",
    "slack_search",
    "slack_breakout_thread",
    "submit_thread_feedback",
    "trigger_automation",
    "update_automation",
    "update_finding",
    "transcribe_audio",
]

if TYPE_CHECKING:
    from openswe.routing.tools import (
        bind_repository,
        bind_slack_channel,
        bind_slack_channel_prefix,
        list_integration_bindings,
        unbind_repository,
        unbind_slack_channel,
        unbind_slack_channel_prefix,
    )
    from openswe.slack.tools.add_reaction import slack_add_reaction
    from openswe.slack.tools.attach_html import slack_attach_html
    from openswe.slack.tools.channels import (
        slack_list_channel_members,
        slack_list_channels,
        slack_post_message,
        slack_search_channel_directory,
    )
    from openswe.slack.tools.move_thread import slack_move_thread
    from openswe.slack.tools.no_reply_needed import slack_no_reply_needed
    from openswe.slack.tools.offer_thread_reply import slack_offer_thread_reply
    from openswe.slack.tools.read_channel_messages import slack_read_channel_messages
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages
    from openswe.slack.tools.reply import slack_reply
    from openswe.slack.tools.request_pr_review import request_pr_review
    from openswe.slack.tools.search import slack_search
    from openswe.slack.tools.start_new_thread import slack_breakout_thread
    from openswe.tools.add_finding import add_finding
    from openswe.tools.add_managed_tools_server import add_managed_tools_server
    from openswe.tools.apps import preview_app, publish_app
    from openswe.tools.automations import (
        create_automation,
        delete_automation,
        list_automations,
        trigger_automation,
        update_automation,
    )
    from openswe.tools.background_execute import background_execute
    from openswe.tools.background_task import background_task
    from openswe.tools.connect_managed_tools import connect_managed_tools
    from openswe.tools.create_sandbox_file_download_url import create_sandbox_file_download_url
    from openswe.tools.discover_managed_tools import discover_managed_tools
    from openswe.tools.expedite_pr_approval import expedite_pr_approval
    from openswe.tools.expose_port import expose_port
    from openswe.tools.fetch_review_diff import fetch_review_diff
    from openswe.tools.fetch_url import fetch_url
    from openswe.tools.http_request import http_request
    from openswe.tools.list_findings import list_findings
    from openswe.tools.list_review_findings import list_review_findings
    from openswe.tools.listen_events import list_event_types, listen_events
    from openswe.tools.manage_baby_sit import manage_baby_sit
    from openswe.tools.merge_expedited_pr import merge_expedited_pr
    from openswe.tools.monitor import monitor
    from openswe.tools.open_pull_request import link_pull_request, open_pull_request
    from openswe.tools.organization_skills import delete_organization_skill, save_organization_skill
    from openswe.tools.output_iframe import output_iframe
    from openswe.tools.proactivity import (
        accept_proactive_offer,
        record_proactive_offer,
    )
    from openswe.tools.projects import (
        create_project,
        list_projects,
        move_thread_to_project,
        share_project,
        unshare_project,
        update_project,
    )
    from openswe.tools.publish_artifact import publish_artifact
    from openswe.tools.publish_review import publish_review
    from openswe.tools.read_only_sql import read_only_sql
    from openswe.tools.read_user_settings import read_user_settings
    from openswe.tools.recheck_pr_approval import recheck_pr_approval
    from openswe.tools.record_dictation_transcript import record_dictation_transcript
    from openswe.tools.record_human_input import record_human_input
    from openswe.tools.repair_data import execute_database_sql, write_database_rows
    from openswe.tools.reply_to_finding_thread import reply_to_finding_thread
    from openswe.tools.report_platform_issue import report_platform_issue
    from openswe.tools.request_human_review import (
        assign_human_reviewer,
        auto_assign_human_reviewer,
        dismiss_human_review_request,
        get_human_review_status,
        request_human_review,
    )
    from openswe.tools.request_rollout_check import request_rollout_check
    from openswe.tools.request_terminal_command import request_terminal_command
    from openswe.tools.resolve_finding_thread import resolve_finding_thread
    from openswe.tools.review_apps import save_app_document
    from openswe.tools.save_user_instructions import save_user_instructions
    from openswe.tools.save_user_settings import save_user_settings
    from openswe.tools.schedule_thread_wakeup import schedule_thread_wakeup
    from openswe.tools.search_pull_requests import search_pull_requests
    from openswe.tools.send_announcement import send_announcement
    from openswe.tools.settings import patch_settings, read_settings
    from openswe.tools.snapshotctl import snapshotctl
    from openswe.tools.submit_thread_feedback import submit_thread_feedback
    from openswe.tools.switch_to_performance_model import switch_to_performance_model
    from openswe.tools.threads import (
        get_thread,
        list_threads,
        manage_thread,
        reorder_sidebar_threads,
        reorder_thread_pins,
        start_thread,
    )
    from openswe.tools.transcribe_audio import transcribe_audio
    from openswe.tools.update_finding import update_finding
    from openswe.tools.upload_session import upload_session
    from openswe.tools.usage import read_usage
    from openswe.tools.user_skills import delete_user_skill, save_user_skill


def _load_export(name: str) -> Any:
    module_name = _TOOL_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    package = None if module_name.startswith("openswe.") else __name__
    value = getattr(import_module(module_name, package), name)
    globals()[name] = value
    return value


class _LazyToolsModule(ModuleType):
    def __getattribute__(self, name: str) -> Any:
        module_map = ModuleType.__getattribute__(self, "__dict__").get("_TOOL_MODULES", {})
        if name not in module_map:
            return ModuleType.__getattribute__(self, name)
        # Prefer public exports over same-named submodule attributes set by importlib.
        existing = ModuleType.__getattribute__(self, "__dict__").get(name)
        if existing is not None and not isinstance(existing, ModuleType):
            return existing
        return _load_export(name)


def __getattr__(name: str) -> Any:
    return _load_export(name)


sys.modules[__name__].__class__ = _LazyToolsModule
