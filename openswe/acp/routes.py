"""``/acp``: Robin as an ACP agent, one JSON-RPC message per WebSocket text frame.

The handshake carries the person's credentials, as ``robin acp`` sends them: a LangSmith
personal access token, or the CLI's Robin session cookie. A session cookie is ambient in
a browser, so a handshake that carries one must come from one of the dashboard's own
origins, as every other cookie-authenticated WebSocket must; a browser can't set the
headers a token travels in.
"""

from typing import cast

from fastapi import APIRouter, HTTPException, WebSocket

from acp import Agent
from acp.agent.connection import AgentSideConnection
from acp.ws.server import handle_websocket
from openswe.acp.agent import RobinAcpAgent
from openswe.dashboard.oauth import COOKIE_NAME, require_same_origin
from openswe.threads.principals import require_principal

router = APIRouter(tags=["acp"])


@router.websocket("/acp")
async def acp(websocket: WebSocket) -> None:
    try:
        if websocket.cookies.get(COOKIE_NAME):
            require_same_origin(websocket)
        principal = await require_principal(websocket)
        if principal.machine:
            raise HTTPException(403, "ACP connections are for people")
    except HTTPException as exc:
        await websocket.close(code=1008, reason=str(exc.detail)[:123])
        return
    agents: list[RobinAcpAgent] = []

    def agent(conn: AgentSideConnection) -> Agent:
        made = RobinAcpAgent(conn, principal)
        agents.append(made)
        # The SDK routes only the methods an agent has (RobinAcpAgent's docstring).
        return cast("Agent", made)

    try:
        await handle_websocket(agent, websocket)
    finally:
        for made in agents:
            await made.close()
