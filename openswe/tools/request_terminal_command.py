from typing import Annotated
from urllib.parse import urlencode

from fastapi import HTTPException
from langchain_core.tools import InjectedToolCallId
from langgraph.prebuilt import InjectedState
from pydantic import Field, ValidationError

from openswe.middleware.require_user_reply import current_reply_surface
from openswe.run_auth import RunAuth
from openswe.run_config import RunConfig
from openswe.sandboxes.this_mac import MacSandbox
from openswe.slack.tools.reply import send_slack_reply
from openswe.threads.handlers import get_dashboard_terminal_sandbox
from openswe.threads.terminal import TERMINAL_COMMAND_LIMIT, TerminalCommand
from openswe.utils.dashboard_links import dashboard_thread_url


async def request_terminal_command(
    command: Annotated[str, Field(min_length=1, max_length=TERMINAL_COMMAND_LIMIT)],
    reason: Annotated[str, Field(min_length=1, max_length=1000)],
    state: Annotated[dict[str, object] | None, InjectedState] = None,
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
) -> dict[str, object]:
    """Ask the person to run an interactive command in the cloud terminal."""
    cfg = RunConfig.from_runtime()
    auth = RunAuth.from_config()
    login = auth.person.subject
    if (
        not (cfg.thread_id and login and tool_call_id)
        or cfg.unattended
        or (cfg.source not in {"dashboard", "slack"})
    ):
        return {"success": False, "error": "Terminal requests require an interactive Robin thread"}
    try:
        spec = TerminalCommand(type="command", command=command)
    except ValidationError:
        return {"success": False, "error": "Use one non-empty printable shell command"}
    try:
        sandbox_id, _ = await get_dashboard_terminal_sandbox(
            cfg.thread_id, login, email=cfg.user_email
        )
    except HTTPException as exc:
        return {"success": False, "error": str(exc.detail)}
    if MacSandbox.names(sandbox_id):
        return {"success": False, "error": "This thread does not have a cloud sandbox"}

    surface = current_reply_surface(state) if state is not None else cfg.source
    if surface == "slack":
        thread_url = dashboard_thread_url(cfg.thread_id)
        if not thread_url:
            return {"success": False, "error": "No dashboard link is configured for this thread"}
        url = f"{thread_url}?{urlencode({'terminal': tool_call_id})}"
        posted = await send_slack_reply(
            f"[Open the command]({url}) in Robin. Nothing runs until you click Play.",
            "final",
            state=state,
        )
        if posted.get("success") is not True:
            return {"success": False, "error": posted.get("error", "Could not send Slack link")}
    return {
        "success": True,
        "request_id": tool_call_id,
        "command": spec.command,
        "reason": reason,
    }
