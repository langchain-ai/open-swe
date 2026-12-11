"""The caller's MCP servers grouped by the LangSmith Agent Auth connection they share, and,
on the bot's page, the connections with no MCP server Robin's bot profile holds a
credential for."""

from collections.abc import Collection, Mapping, Sequence
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from openswe.connections.hosts import BuiltinHosts, HostPattern
from openswe.mcp.managed import ManagedServer


class SandboxUse(BaseModel):
    slug: str
    hosts: list[str]
    builtin: bool
    enabled: bool
    eligible: bool
    reason: str | None = None


class AgentAuthConnection(BaseModel):
    """A workspace Agent Auth connection, with its OAuth provider's origins."""

    id: str
    slug: str
    display_name: str
    kind: str
    """Agent Auth's credential kind: ``oauth2`` or ``secret``."""
    oauth_provider_id: str | None = None
    allowed_origins: list[str] = []
    internal: bool = False
    """Whether it belongs to a LangSmith service, as LMT's and Fleet's own connections do."""


class ConnectionRow(BaseModel):
    """One connection, with every server that runs on its credential."""

    slug: str
    """The Agent Auth connection's slug; ``server:<id>`` for a server LMT reports none for."""
    name: str
    icon_url: str | None = None
    icon_dark_url: str | None = None
    kind: Literal["none", "oauth", "secret"]
    status: Literal["connected", "needs_connect", "expired"]
    servers: list[ManagedServer]
    sandbox: SandboxUse | None = None
    """Whether sandboxes may use this connection; none for a server with no connection slug."""
    suggested_hosts: list[str] = []
    """Hosts its OAuth provider is bound to in Agent Auth, to pre-fill the hosts it answers."""


class ConnectionsView(BaseModel):
    configured: bool
    langsmith_connected: bool = False
    connections: list[ConnectionRow] = []


class Eligibility:
    @classmethod
    def of(cls, row: ConnectionRow, *, stored_hosts: Sequence[str] = ()) -> tuple[bool, str | None]:
        """Whether a connection may be turned on for sandbox use, or the reason it may not."""
        slug = row.slug
        if row.kind == "none":
            return False, "Needs no sign-in"
        if any(server.credential_source == "workspace" for server in row.servers):
            return False, "Uses a workspace credential"
        if slug.startswith("mt-") and row.kind == "secret":
            return False, "Internal API key"
        if slug.startswith("mt-"):
            # LMT's own OAuth app: its token works only on its MCP server, not the
            # provider's REST API.
            return False, "Its sign-in only works for its MCP server"
        if slug == "langsmith-slack" or "github" in slug:
            return False, "Not available to the sandbox"
        if BuiltinHosts.of(slug) is None and not stored_hosts:
            return False, "Pick the hosts it may answer for"
        return True, None


class ConnectionRows:
    MANAGED_PREFIX = "langsmith-"
    LMT_PREFIXES = ("mt-", MANAGED_PREFIX)
    """LMT's own connections, which belong to its servers: one with no server in the kit
    is one the kit leaves out, never a connection of its own."""
    PROVIDER_NAMES = {
        "google": "Google",
        "slack": "Slack",
        "linear": "Linear",
        "linkedin": "LinkedIn",
        "microsoft": "Microsoft",
        "salesforce": "Salesforce",
        "github": "GitHub",
        "github-app": "GitHub App",
        "arcade": "Arcade",
        "slack-user": "Slack",
    }

    @classmethod
    def _name(cls, slug: str, first: ManagedServer) -> str:
        """A managed connection is named after its provider, which its servers share."""
        if not slug.startswith(cls.MANAGED_PREFIX):
            return first.name
        provider = slug.removeprefix(cls.MANAGED_PREFIX)
        return cls.PROVIDER_NAMES.get(provider) or provider[:1].upper() + provider[1:] or first.name

    @classmethod
    def of(
        cls, servers: Sequence[ManagedServer], *, enabled: Mapping[str, Sequence[str]] | None = None
    ) -> list[ConnectionRow]:
        """One row per connection, at the position of its first server.

        ``enabled`` is the stored sandbox opt-ins (slug to hosts); a row's ``sandbox`` is filled
        from it for every connection that has a slug.
        """
        grouped: dict[str, list[ManagedServer]] = {}
        for server in servers:
            grouped.setdefault(server.connection_slug or f"server:{server.id}", []).append(server)
        rows = [cls._row(slug, members) for slug, members in grouped.items()]
        if enabled is None:
            return rows
        return [
            row
            if row.slug.startswith("server:")
            else row.model_copy(update={"sandbox": cls._sandbox(row, enabled)})
            for row in rows
        ]

    @classmethod
    def api_only(
        cls, connections: Sequence[AgentAuthConnection], present: Collection[str] = ()
    ) -> list[AgentAuthConnection]:
        """The connections with no MCP server the bot's page lists, leaving out those in
        ``present`` and those a LangSmith service owns (LMT's by slug too): OAuth and API
        keys, which Robin's profile holds for what an admin stored."""
        seen = set(present)
        found: list[AgentAuthConnection] = []
        for connection in connections:
            slug = connection.slug
            if slug in seen or connection.internal or slug.startswith(cls.LMT_PREFIXES):
                continue
            if connection.kind in ("oauth2", "secret"):
                seen.add(slug)
                found.append(connection)
        return found

    @classmethod
    def with_api_only(
        cls,
        rows: Sequence[ConnectionRow],
        connections: Sequence[AgentAuthConnection],
        *,
        enabled: Mapping[str, Sequence[str]] | None = None,
    ) -> list[ConnectionRow]:
        """``rows``, then a connected row with no servers for each of ``api_only``'s
        ``connections``, which Robin's bot profile holds a credential for; ``enabled``
        fills ``sandbox`` as ``of`` does."""
        added = [
            ConnectionRow(
                slug=connection.slug,
                name=connection.display_name,
                kind="oauth" if connection.kind == "oauth2" else "secret",
                status="connected",
                servers=[],
                suggested_hosts=cls.origin_hosts(connection.allowed_origins),
            )
            for connection in cls.api_only(connections, {row.slug for row in rows})
        ]
        if enabled is not None:
            added = [
                row.model_copy(update={"sandbox": cls._sandbox(row, enabled)}) for row in added
            ]
        return [*rows, *added]

    @staticmethod
    def origin_hosts(origins: Sequence[str]) -> list[HostPattern]:
        """The hosts of the HTTPS, default-port ``origins`` that are host patterns, once each.

        The callback reads a token for ``https://<host>``, and Agent Auth matches whole
        origins, so an origin on ``http`` or another port can never hand out that token.
        """
        hosts: list[HostPattern] = []
        for origin in origins:
            try:
                parts = urlsplit(origin)
                if parts.scheme.lower() != "https" or parts.port not in (None, 443):
                    continue
                host = HostPattern.parse(parts.hostname or "")
            except ValueError:
                continue
            if host not in hosts:
                hosts.append(host)
        return hosts

    @staticmethod
    def _sandbox(row: ConnectionRow, enabled: Mapping[str, Sequence[str]]) -> SandboxUse:
        builtin = BuiltinHosts.of(row.slug)
        stored = list(enabled.get(row.slug, ()))
        eligible, reason = Eligibility.of(row, stored_hosts=stored)
        return SandboxUse(
            slug=row.slug,
            hosts=[str(host) for host in builtin.hosts] if builtin else stored,
            builtin=builtin is not None,
            enabled=row.slug in enabled,
            eligible=eligible,
            reason=reason,
        )

    @staticmethod
    def _row(slug: str, members: list[ManagedServer]) -> ConnectionRow:
        first = members[0]
        if any(server.connected for server in members):
            status = "connected"
        elif any(server.credential_status == "needs_reconnect" for server in members):
            status = "expired"
        else:
            status = "needs_connect"
        return ConnectionRow(
            slug=slug,
            name=ConnectionRows._name(slug, first),
            icon_url=first.icon_url,
            icon_dark_url=first.icon_dark_url,
            kind=first.kind,
            status=status,
            servers=members,
        )
