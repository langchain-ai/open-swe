"""Dashboard API for LangSmith Managed Tools."""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from openswe.audit_logs.middleware import audit_endpoint
from openswe.dashboard.deps import ADMIN_DEP, SESSION_DEP
from openswe.dashboard.oauth import session_user_id
from openswe.dashboard.principal import LangSmithCaller
from openswe.mcp.cards import ChoiceAnswer, ChoiceRefused, ConnectCard, connect_service
from openswe.mcp.choices import McpChoices
from openswe.mcp.managed import (
    BotKitViewer,
    LangSmithNotConnected,
    ManagedServer,
    ManagedToolsError,
    NewServer,
    PersonalTools,
    managed_tools_configured,
)
from openswe.threads.plan_api import fetch_thread_metadata
from openswe.threads.summary import thread_is_owner

logger = logging.getLogger(__name__)


class ManagedToolsView(BaseModel):
    """The caller's own LMT services: those they connected, and those they could."""

    configured: bool
    langsmith_connected: bool = False
    servers: list[ManagedServer] = []


class BotToolsView(BaseModel):
    """The services in Robin's bot kit, and whether the bot's LMT profile can use each."""

    configured: bool
    langsmith_connected: bool = False
    """Whether the admin's own LangSmith sign-in, which LMT requires to read a kit, works."""
    servers: list[ManagedServer] = []


class ManagedConnectResponse(BaseModel):
    connected: bool
    url: str | None = None


router = APIRouter()


def _managed_error(exc: ManagedToolsError) -> HTTPException:
    return HTTPException(409 if isinstance(exc, LangSmithNotConnected) else 502, str(exc))


@router.get("/my-managed-tools", response_model=ManagedToolsView)
async def api_my_managed_tools(session: dict[str, Any] = SESSION_DEP) -> ManagedToolsView:
    if not managed_tools_configured():
        return ManagedToolsView(configured=False)
    try:
        # A page a person looks at asks LangSmith now, not the runs' cached copy.
        servers = await PersonalTools.for_request(session).kit_servers(fresh=True)
    except LangSmithNotConnected:
        return ManagedToolsView(configured=True)
    except ManagedToolsError as exc:
        raise _managed_error(exc) from None
    return ManagedToolsView(
        configured=True,
        langsmith_connected=True,
        servers=[server for server in servers if server.enabled],
    )


@router.get("/managed-tools/bot", response_model=BotToolsView)
async def api_bot_managed_tools(session: dict[str, Any] = ADMIN_DEP) -> BotToolsView:
    """What the bot kit offers runs outside private threads; credentials are managed in
    LangSmith, so this only reports them."""
    viewer = BotKitViewer.for_request(session)
    if not viewer.configured():
        return BotToolsView(configured=False)
    try:
        servers = await viewer.kit_servers(fresh=True)
    except LangSmithNotConnected:
        return BotToolsView(configured=True)
    except ManagedToolsError as exc:
        raise _managed_error(exc) from None
    return BotToolsView(
        configured=True,
        langsmith_connected=True,
        servers=[server for server in servers if server.enabled],
    )


async def _card(thread_id: str, card_id: str, session: dict[str, Any]) -> ConnectCard:
    """The connect card the agent offered this person in their thread."""
    card = await ConnectCard.load(
        thread_id, card_id, session["sub"], LangSmithCaller.of_request(session)
    )
    if card is None:
        raise HTTPException(404, "Unknown connect card")
    return card


@router.post("/my-managed-tools/connect/{server}", response_model=ManagedConnectResponse)
@audit_endpoint
async def api_connect_managed_tool(
    server: str,
    thread_id: str | None = None,
    card: str | None = None,
    session: dict[str, Any] = SESSION_DEP,
) -> ManagedConnectResponse:
    """A consent link for one service; from a thread's card, the thread resumes once connected."""
    try:
        if thread_id and card:
            link = await (await _card(thread_id, card, session)).connect(server)
        else:
            link = await connect_service(
                session["sub"], server, LangSmithCaller.of_request(session)
            )
    except ManagedToolsError as exc:
        raise HTTPException(400, str(exc)) from None
    return ManagedConnectResponse(connected=link is None, url=link.url if link else None)


@router.delete("/my-managed-tools/services/{server}", status_code=204)
@audit_endpoint
async def api_disconnect_managed_tool(server: str, session: dict[str, Any] = SESSION_DEP) -> None:
    """Remove the caller's own LangSmith connection to one service."""
    try:
        await PersonalTools.for_request(session).disconnect(server)
    except ManagedToolsError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/my-managed-tools/servers", response_model=ManagedServer, status_code=201)
@audit_endpoint
async def api_add_managed_server(
    new: NewServer, session: dict[str, Any] = SESSION_DEP
) -> ManagedServer:
    """Register an MCP server in LangSmith that only the caller sees and uses."""
    try:
        return await PersonalTools.for_request(session).add_server(new)
    except ManagedToolsError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/my-managed-tools/proposed-server", response_model=ManagedServer | None)
async def api_get_proposed_managed_server(
    thread_id: str, card: str, session: dict[str, Any] = SESSION_DEP
) -> ManagedServer | None:
    """The server a thread's card added once its owner confirmed it; null while unconfirmed."""
    try:
        return await (await _card(thread_id, card, session)).added()
    except ManagedToolsError as exc:
        raise _managed_error(exc) from None


@router.post("/my-managed-tools/proposed-server", response_model=ManagedServer, status_code=201)
@audit_endpoint
async def api_add_proposed_managed_server(
    thread_id: str, card: str, session: dict[str, Any] = SESSION_DEP
) -> ManagedServer:
    """Confirm the server a thread's card proposed. What is registered comes from the
    stored card, so the request chooses no name or URL."""
    try:
        return await (await _card(thread_id, card, session)).add_proposed()
    except ManagedToolsError as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/my-managed-tools/servers/{server}", status_code=204)
@audit_endpoint
async def api_remove_managed_server(server: str, session: dict[str, Any] = SESSION_DEP) -> None:
    """Delete a server the caller registered for themselves."""
    try:
        await PersonalTools.for_request(session).remove_server(server)
    except ManagedToolsError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/my-managed-tools/connect/{server}")
async def connect_managed_tool_from_card(
    server: str, thread_id: str | None = None, card: str | None = None
) -> RedirectResponse:
    """Where Connect buttons already posted in Slack point: on to the Connections page,
    which connects the service as whoever is signed in there."""
    return RedirectResponse(ConnectCard.connections_url(server, thread_id, card), status_code=302)


class McpChoiceOption(BaseModel):
    value: str
    label: str


class McpChoiceView(BaseModel):
    """A question an MCP server asked the thread's owner, which they have not answered."""

    fingerprint: str
    tool: str
    message: str
    options: list[McpChoiceOption]


class McpChoicesView(BaseModel):
    choices: list[McpChoiceView]


class McpChoiceAnswer(BaseModel):
    value: str = Field(min_length=1, max_length=256)


class McpChoiceAnswered(BaseModel):
    choice: str


@router.get("/mcp-choices/{thread_id}", response_model=McpChoicesView)
async def api_mcp_choices(thread_id: str, session: dict[str, Any] = SESSION_DEP) -> McpChoicesView:
    """The questions MCP servers asked the caller in their thread."""
    if not thread_is_owner(await fetch_thread_metadata(thread_id), session["sub"]):
        raise HTTPException(404, "thread not found")
    pending = await McpChoices(thread_id).pending()
    return McpChoicesView(
        choices=[
            McpChoiceView(
                fingerprint=fingerprint,
                tool=str(record.get("tool")),
                message=str(record.get("message")),
                options=[
                    McpChoiceOption(value=value, label=label)
                    for value, label in McpChoices.options(record)
                ],
            )
            for fingerprint, record in pending.items()
        ]
    )


@router.post("/mcp-choices/{thread_id}/{fingerprint}", response_model=McpChoiceAnswered)
@audit_endpoint
async def api_answer_mcp_choice(
    thread_id: str,
    fingerprint: str,
    body: McpChoiceAnswer,
    session: dict[str, Any] = SESSION_DEP,
) -> McpChoiceAnswered:
    """Answer the question with the owner's choice; a run then calls the tool again."""
    user_id = session_user_id(session)
    if user_id is None:
        raise HTTPException(403, "Sign in again before answering this question")
    try:
        answer = await ChoiceAnswer.record(
            thread_id, fingerprint, body.value, login=session["sub"], user_id=user_id
        )
    except ChoiceRefused as refused:
        raise HTTPException(409, str(refused)) from None
    # Started before the reply: the answer is saved, so a run lost here can't be asked for again.
    await answer.resume()
    return McpChoiceAnswered(choice=answer.title)
