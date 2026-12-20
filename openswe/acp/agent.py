"""Robin's ACP agent: one per connection, for the person who opened it.

Its methods are the ACP v1 requests it answers; the SDK answers any other with
``method_not_found``, so this class doesn't take the SDK's ``Agent`` protocol, whose
unimplemented methods would answer as if they had worked.
"""

import logging
import uuid
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Final, Literal

from fastapi import HTTPException

from acp import PROTOCOL_VERSION, RequestError
from acp.agent.connection import AgentSideConnection
from acp.schema import (
    AgentCapabilities,
    AuthenticateResponse,
    ClientCapabilities,
    CloseSessionResponse,
    DeleteSessionResponse,
    Implementation,
    InitializeResponse,
    InitialSessionConfigOption1,
    InitialSessionConfigOption2,
    ListSessionsResponse,
    LoadSessionResponse,
    McpCapabilities,
    NewSessionResponse,
    PromptCapabilities,
    PromptResponse,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionDeleteCapabilities,
    SessionInfo,
    SessionListCapabilities,
    SessionResumeCapabilities,
    SetSessionConfigOptionResponse,
    TerminalAuthMethod,
)
from openswe.acp.options import SessionOptions
from openswe.acp.session import AcpSession, PromptBlock
from openswe.threads.handlers import delete_dashboard_thread
from openswe.threads.listing import list_dashboard_threads_page
from openswe.threads.principals import Principal
from openswe.threads.runtimes import RUNTIMES, MdaRuntime
from openswe.threads.store import THREADS

logger = logging.getLogger(__name__)

_SESSIONS_PAGE: Final = 50
# The ``_meta`` key of a prompt's message id, which a client that gives one (``robin acp``
# does) can tell its own messages by when the session's history is replayed to it.
MESSAGE_ID_META: Final = "robin/messageId"
SANDBOX_UNSUPPORTED: Final = "Robin's ACP agent doesn't serve threads on a sandbox deployment yet"
# What a client runs, as the agent's own command with these arguments, to sign in.
LOGIN_METHOD: Final = TerminalAuthMethod(
    type="terminal",
    id="robin-login",
    name="Log in to Robin",
    description="Sign in with your Robin account in the browser",
    args=["login"],
)

type InitialOption = InitialSessionConfigOption1 | InitialSessionConfigOption2


class RobinAcpAgent:
    """The ACP agent one person's connection talks to; each session is one of their
    threads."""

    def __init__(self, conn: AgentSideConnection, principal: Principal) -> None:
        self.conn = conn
        self.principal = principal
        self.sessions: dict[str, AcpSession] = {}
        self.compaction = False

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **_: object,
    ) -> InitializeResponse:
        session = client_capabilities.session if client_capabilities else None
        self.compaction = session is not None and session.compaction is not None
        return InitializeResponse(
            protocol_version=min(protocol_version, PROTOCOL_VERSION),
            agent_capabilities=AgentCapabilities(
                load_session=True,
                prompt_capabilities=PromptCapabilities(image=True, embedded_context=True),
                mcp_capabilities=McpCapabilities(http=False, sse=False),
                session_capabilities=SessionCapabilities(
                    list=SessionListCapabilities(),
                    delete=SessionDeleteCapabilities(),
                    resume=SessionResumeCapabilities(),
                    close=SessionCloseCapabilities(),
                ),
            ),
            auth_methods=[LOGIN_METHOD],
            agent_info=Implementation(
                name="robin", title="Robin", version=version("open-swe-agent")
            ),
        )

    async def authenticate(self, method_id: str, **_: object) -> AuthenticateResponse:
        """The connection is signed in already; a client that signs in again changes
        nothing."""
        return AuthenticateResponse()

    async def new_session(
        self,
        cwd: str,
        config_options: list[InitialOption] | None = None,
        **_: object,
    ) -> NewSessionResponse:
        """A session for a thread its first prompt creates."""
        session = await self._unstarted(str(uuid.uuid7()))
        for option in config_options or []:
            if isinstance(option.value, str):
                await session.choose(option.config_id, option.value)
        return NewSessionResponse(
            session_id=session.thread_id, config_options=session.config_options
        )

    async def load_session(self, cwd: str, session_id: str, **_: object) -> LoadSessionResponse:
        session = await self._open(session_id, replay=True)
        return LoadSessionResponse(config_options=session.config_options)

    async def resume_session(self, session_id: str, cwd: str, **_: object) -> ResumeSessionResponse:
        session = await self._open(session_id, replay=False)
        return ResumeSessionResponse(config_options=session.config_options)

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        archived: Literal["exclude", "include", "only"] | str | None = None,
        **_: object,
    ) -> ListSessionsResponse:
        """The person's own threads, most recently updated first."""
        try:
            offset = int(cursor) if cursor else 0
        except ValueError as exc:
            raise RequestError.invalid_params({"cursor": cursor}) from exc
        resolved = {"include": None, "only": True}.get(archived or "exclude", False)
        page = await list_dashboard_threads_page(
            self.principal.person,
            email=self.principal.email,
            limit=_SESSIONS_PAGE,
            offset=offset,
            resolved=resolved,
            scope="interactive",
            owned=True,
        )
        sessions: list[SessionInfo] = []
        for summary in page["items"]:
            updated_at = summary.get("updatedAt")
            sessions.append(
                SessionInfo(
                    session_id=str(summary["id"]),
                    cwd=cwd or "/",
                    title=summary.get("title") or None,
                    updated_at=datetime.fromtimestamp(updated_at / 1000, UTC).isoformat()
                    if isinstance(updated_at, int)
                    else None,
                    archived=bool(summary.get("resolved")),
                )
            )
        return ListSessionsResponse(
            sessions=sessions,
            next_cursor=str(offset + len(page["items"])) if page.get("hasMore") else None,
        )

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **_: object
    ) -> SetSessionConfigOptionResponse:
        if not isinstance(value, str):
            raise RequestError.invalid_params({"configId": config_id, "value": value})
        session = self._session(session_id)
        return SetSessionConfigOptionResponse(config_options=await session.choose(config_id, value))

    async def prompt(
        self, session_id: str, prompt: list[PromptBlock], **meta: object
    ) -> PromptResponse:
        message_id = meta.get(MESSAGE_ID_META)
        if message_id is not None:
            try:
                message_id = str(uuid.UUID(str(message_id)))
            except ValueError as exc:
                raise RequestError.invalid_params({MESSAGE_ID_META: message_id}) from exc
        return await self._session(session_id).prompt(prompt, message_id)

    async def cancel(self, session_id: str, **_: object) -> None:
        session = self.sessions.get(session_id)
        if session is not None:
            await session.cancel()

    async def close_session(self, session_id: str, **_: object) -> CloseSessionResponse:
        session = self.sessions.pop(session_id, None)
        if session is not None:
            await session.close()
        return CloseSessionResponse()

    async def delete_session(self, session_id: str, **_: object) -> DeleteSessionResponse:
        session = self.sessions.pop(session_id, None)
        if session is not None:
            await session.close()
            if not session.started:
                return DeleteSessionResponse()
        try:
            await delete_dashboard_thread(
                session_id, self.principal.person, email=self.principal.email
            )
        except HTTPException as exc:
            raise AcpSession.refusal(exc) from exc
        return DeleteSessionResponse()

    async def close(self) -> None:
        """Stop following every session's thread, as the connection ends."""
        sessions, self.sessions = list(self.sessions.values()), {}
        for session in sessions:
            await session.close()

    async def _unstarted(self, session_id: str) -> AcpSession:
        await self._followable(await RUNTIMES.dashboard_runtime(self.principal.person))
        options = await SessionOptions.for_person(self.principal.person, repos=True)
        session = self.sessions[session_id] = AcpSession(
            self.conn,
            self.principal,
            session_id,
            options,
            options.defaults(),
            started=False,
            compaction=self.compaction,
        )
        return session

    @staticmethod
    async def _followable(runtime: MdaRuntime) -> None:
        """Raises unless sessions can follow threads on ``runtime``: they read the
        threads' transcripts, which a sandbox deployment doesn't serve."""
        if await runtime.on_sandbox():
            raise RequestError.invalid_request({"message": SANDBOX_UNSUPPORTED})

    async def _open(self, session_id: str, *, replay: bool) -> AcpSession:
        """A session for an existing thread, following it.

        Resuming a session whose thread its first prompt hasn't created yet, as a client
        reconnecting does, opens it again unstarted. Its id must be a UUID, as the thread
        it creates takes it.
        """
        if (open_session := self.sessions.pop(session_id, None)) is not None:
            await open_session.close()
        try:
            uuid.UUID(session_id)
        except ValueError as exc:
            raise RequestError.invalid_params({"sessionId": session_id}) from exc
        thread = await THREADS.get(session_id)
        if thread is None:
            if replay:
                raise RequestError.resource_not_found(session_id)
            return await self._unstarted(session_id)
        try:
            self.principal.assert_can_read(thread.metadata)
        except HTTPException as exc:
            raise AcpSession.refusal(exc) from exc
        if thread.runtime == "mda":
            await self._followable(RUNTIMES.mda_runtime_for(thread.metadata))
        options = await SessionOptions.for_person(self.principal.person, repos=False)
        session = AcpSession(
            self.conn,
            self.principal,
            session_id,
            options,
            options.of_thread(thread.metadata),
            started=True,
            compaction=self.compaction,
        )
        try:
            await session.open(replay=replay)
        except HTTPException as exc:
            raise AcpSession.refusal(exc) from exc
        self.sessions[session_id] = session
        return session

    def _session(self, session_id: str) -> AcpSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise RequestError.resource_not_found(session_id)
        return session
