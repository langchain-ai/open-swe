"""The connections page: each connection, and whether sandboxes may use it."""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

from openswe.audit_logs.middleware import audit_endpoint
from openswe.connections.hosts import BuiltinHosts, HostPattern
from openswe.connections.live import LiveSandboxes
from openswe.connections.sandbox_use import (
    BotProfileConnections,
    BotSandboxUse,
    KitConnections,
    PersonSandboxUse,
    ThreadConnections,
)
from openswe.connections.tokens import AgentAuthDirectory, AgentAuthUnavailable
from openswe.connections.views import ConnectionRow, ConnectionRows, ConnectionsView, Eligibility
from openswe.dashboard.deps import ADMIN_DEP, SESSION_DEP
from openswe.dashboard.principal import DashboardPrincipal
from openswe.mcp.managed import BotTools
from openswe.mcp.routes import (
    BotToolsView,
    ManagedToolsView,
    api_bot_managed_tools,
    api_my_managed_tools,
)
from openswe.users import User

router = APIRouter()


class SandboxToggle(BaseModel):
    enabled: bool
    hosts: list[str] | None = None
    """The hosts a connection without built-in ones may answer for; refused for one with."""


class SandboxToggles:
    """A page of connections, with the sandbox opt-ins kept for it: a person's lists their
    kit's servers, the bot's those of Robin's bot kit and the connections with no MCP server
    its profile holds a credential for."""

    MAX_HOSTS = 20

    def __init__(
        self,
        store: PersonSandboxUse | BotSandboxUse,
        bot_profile: BotProfileConnections | None = None,
        reapply: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        self.store = store
        self.reapply = reapply
        self.bot_profile = bot_profile

    @staticmethod
    async def user(session: dict[str, Any]) -> User:
        """The session person, whose opt-ins are kept by their ``users.id``."""
        user = await DashboardPrincipal.from_session(session).user()
        if user is None:
            raise HTTPException(401, "Sign in again to change sandbox access")
        return user

    @classmethod
    async def for_person(cls, session: dict[str, Any], *, live: bool = False) -> SandboxToggles:
        """The session person's page; ``live`` to have their live sandboxes follow changes."""
        user = await cls.user(session)
        reapply = partial(LiveSandboxes.reapply_personal, user.id) if live else None
        return cls(PersonSandboxUse(user.id), reapply=reapply)

    @classmethod
    def for_bot(cls, *, live: bool = False) -> SandboxToggles:
        reapply = LiveSandboxes.reapply_shared if live else None
        return cls(BotSandboxUse(), BotProfileConnections(BotTools()), reapply)

    async def page(self, view: ManagedToolsView | BotToolsView) -> ConnectionsView:
        enabled = await self.store.enabled()
        rows = ConnectionRows.of(view.servers, enabled=enabled)
        if view.langsmith_connected and self.bot_profile is not None:
            rows = await self.bot_profile.rows(rows, enabled)
        return ConnectionsView(
            configured=view.configured,
            langsmith_connected=view.langsmith_connected,
            connections=rows,
        )

    @staticmethod
    def upstreams(row: ConnectionRow) -> frozenset[str]:
        """The hosts of ``row``'s MCP servers, or a 400 where LMT lists one without its URL:
        Robin can't tell which hosts the connection must never answer, so it never answers."""
        own = KitConnections(servers=tuple(row.servers)).upstream_hosts().get(row.slug, frozenset())
        if own is None:
            raise HTTPException(
                400,
                f"LangSmith doesn't show where {row.name}'s MCP server runs, "
                "so its sandbox use can't be checked",
            )
        return own

    @classmethod
    def hosts(cls, row: ConnectionRow, hosts: list[str] | None) -> list[HostPattern] | None:
        """``hosts`` as stored for ``row``, or a 422 naming the first it may not answer:
        any on a built-in connection, one that isn't a host pattern, and one that matches
        or covers a host GitHub, the tool channel or the connection's own MCP servers
        answer (``*.github.com`` included); and a 422 for more than ``MAX_HOSTS``."""
        if not hosts:
            return None
        if BuiltinHosts.of(row.slug) is not None:
            raise HTTPException(422, f"{row.name} answers only for its built-in hosts")
        own = KitConnections(servers=tuple(row.servers)).upstream_hosts().get(row.slug)
        never = ThreadConnections.never(own or frozenset())
        parsed: list[HostPattern] = []
        for raw in hosts:
            try:
                host = HostPattern.parse(raw)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if taken := next((other for other in never if host.overlaps(other)), None):
                raise HTTPException(422, f"{host} overlaps {taken}, which is answered another way")
            parsed.append(host)
        unique = list(dict.fromkeys(parsed))
        if len(unique) > cls.MAX_HOSTS:
            raise HTTPException(422, f"A connection answers for at most {cls.MAX_HOSTS} hosts")
        return unique

    @staticmethod
    async def within_origins(row: ConnectionRow, hosts: list[HostPattern]) -> None:
        """A 422 for a host outside the origins Agent Auth binds the connection's OAuth
        provider to, where it names any: Agent Auth would refuse its token there. Skipped
        where Agent Auth can't be read, since it refuses such a token anyway."""
        try:
            allowed = await AgentAuthDirectory.allowed_origins(row.slug)
        except AgentAuthUnavailable:
            return
        if not allowed:
            return
        origins = ConnectionRows.origin_hosts(allowed)
        outside = next((h for h in hosts if not any(o.covers(h) for o in origins)), None)
        if outside is None:
            return
        if not origins:
            raise HTTPException(
                422,
                f"Agent Auth allows {row.name} no HTTPS origin on the default port, "
                "so the sandbox can't use it",
            )
        raise HTTPException(
            422,
            f"{outside} is outside the HTTPS origins Agent Auth allows for {row.name}: "
            + ", ".join(str(o) for o in origins),
        )

    async def toggle(
        self,
        view: ManagedToolsView | BotToolsView,
        slug: str,
        body: SandboxToggle,
        tasks: BackgroundTasks,
    ) -> ConnectionRow | None:
        """Turn ``slug`` on or off, or change its hosts. Turning it off, or dropping a host,
        has live sandboxes forget it in the background.

        A stored opt-in whose connection left the page can still be turned off; that returns none.
        """
        before = await self.store.enabled()
        row = next((row for row in (await self.page(view)).connections if row.slug == slug), None)
        gone = row is None or row.sandbox is None
        if gone and (body.enabled or slug not in before):
            raise HTTPException(404, "Unknown connection")
        hosts: list[str] | None = None
        if row is not None and body.enabled:
            picked = self.hosts(row, body.hosts)
            hosts = [str(host) for host in picked] if picked else before.get(slug)
            eligible, reason = Eligibility.of(row, stored_hosts=hosts or ())
            if not eligible:
                raise HTTPException(400, reason)
            self.upstreams(row)
            if picked:
                await self.within_origins(row, picked)
        try:
            await self.store.set(slug, enabled=body.enabled, hosts=hosts)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        dropped = slug in before and (
            not body.enabled or bool(set(before[slug]) - set(hosts or ()))
        )
        if self.reapply is not None and dropped:
            tasks.add_task(self.reapply)
        if gone:
            return None
        return next((row for row in (await self.page(view)).connections if row.slug == slug), None)


@router.get("/my-connections", response_model=ConnectionsView)
async def api_my_connections(session: dict[str, Any] = SESSION_DEP) -> ConnectionsView:
    toggles = await SandboxToggles.for_person(session)
    return await toggles.page(await api_my_managed_tools(session))


@router.get("/admin/bot-connections", response_model=ConnectionsView)
async def api_bot_connections(session: dict[str, Any] = ADMIN_DEP) -> ConnectionsView:
    return await SandboxToggles.for_bot().page(await api_bot_managed_tools(session))


@router.put("/my-connections/{slug:path}/sandbox", response_model=ConnectionRow | None)
@audit_endpoint
async def api_set_my_connection_sandbox(
    slug: str,
    body: SandboxToggle,
    tasks: BackgroundTasks,
    session: dict[str, Any] = SESSION_DEP,
) -> ConnectionRow | None:
    toggles = await SandboxToggles.for_person(session, live=True)
    return await toggles.toggle(await api_my_managed_tools(session), slug, body, tasks)


@router.put("/admin/bot-connections/{slug:path}/sandbox", response_model=ConnectionRow | None)
@audit_endpoint
async def api_set_bot_connection_sandbox(
    slug: str,
    body: SandboxToggle,
    tasks: BackgroundTasks,
    session: dict[str, Any] = ADMIN_DEP,
) -> ConnectionRow | None:
    toggles = SandboxToggles.for_bot(live=True)
    return await toggles.toggle(await api_bot_managed_tools(session), slug, body, tasks)
