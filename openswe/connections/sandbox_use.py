"""Which Agent Auth connections a person, or Robin's bot, turned on for sandbox HTTP calls."""

import asyncio
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import text

from openswe.connections.hosts import BuiltinHosts, CallbackHosts, HostPattern
from openswe.connections.tokens import IDS_TTL_SECONDS, AgentAuthDirectory
from openswe.connections.views import AgentAuthConnection, ConnectionRow, ConnectionRows
from openswe.dashboard.settings_records import SettingsRecords
from openswe.database import postgres
from openswe.mcp.managed import (
    BotTools,
    LangSmithNotConnected,
    ManagedServer,
    ManagedTools,
    ManagedToolsError,
    PersonalTools,
)
from openswe.sandboxes.personal_access import personal_thread
from openswe.tasks.schemas import ThreadMetadata
from openswe.users import User
from openswe.users.records import UserRecords
from openswe.utils.json_types import JsonObject
from openswe.utils.ttl_cache import cached

logger = logging.getLogger(__name__)

_REFUSED = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})


class EnabledConnection(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    slug: str
    hosts: tuple[HostPattern, ...]
    header: str
    scheme: str
    env_var: str | None
    owner: Literal["person", "bot"]
    never: frozenset[str] = frozenset()
    """Normalized hosts this connection never answers, whatever its patterns cover."""

    @staticmethod
    def normalized(host: str) -> str:
        return host.lower().removesuffix(".")

    def header_value(self, token: str) -> str:
        return f"{self.scheme} {token}" if self.scheme else token


class _SandboxOptIns:
    """Opt-ins kept as ``{"connections": {slug: {"hosts": [...]}}, "order": [slug, ...]}``.

    PostgreSQL's JSONB does not keep object key order, so ``order`` carries enable order.
    """

    async def _load(self) -> JsonObject:
        raise NotImplementedError

    async def _save(self, value: JsonObject) -> None:
        raise NotImplementedError

    @staticmethod
    def _connections(value: JsonObject) -> dict[str, JsonValue]:
        found = value.get("connections")
        return dict(found) if isinstance(found, dict) else {}

    @classmethod
    def _order(cls, value: JsonObject) -> list[str]:
        saved = value.get("order")
        order = [slug for slug in saved if isinstance(slug, str)] if isinstance(saved, list) else []
        known = cls._connections(value)
        return [slug for slug in dict.fromkeys(order) if slug in known] + [
            slug for slug in known if slug not in order
        ]

    async def enabled(self) -> dict[str, list[str]]:
        """Slug to the hosts it was turned on for (``[]`` for a built-in), in enable order."""
        value = await self._load()
        connections = self._connections(value)
        result: dict[str, list[str]] = {}
        for slug in self._order(value):
            entry = connections[slug]
            hosts = entry.get("hosts") if isinstance(entry, dict) else None
            result[slug] = (
                [h for h in hosts if isinstance(h, str)] if isinstance(hosts, list) else []
            )
        return result

    @staticmethod
    def _validated(slug: str, hosts: Sequence[str] | None) -> list[str]:
        if BuiltinHosts.of(slug) is not None:
            if hosts:
                raise ValueError(f"{slug} answers only for its built-in hosts")
            return []
        if not hosts:
            raise ValueError(f"{slug} needs at least one host to answer for")
        return list(dict.fromkeys(HostPattern.parse(host) for host in hosts))

    @classmethod
    def _changed(cls, value: JsonObject, slug: str, hosts: list[str] | None) -> JsonObject:
        """``value`` with ``slug``'s hosts set, or ``slug`` removed when ``hosts`` is None. A
        slug turned on goes to the end of the order; one already on keeps its place."""
        connections = cls._connections(value)
        order = cls._order(value)
        if hosts is None:
            connections.pop(slug, None)
            order = [other for other in order if other != slug]
        else:
            if slug not in connections:
                order.append(slug)
            connections[slug] = {"hosts": list(hosts)}
        return {**value, "connections": connections, "order": order}

    async def set(self, slug: str, *, enabled: bool, hosts: Sequence[str] | None) -> None:
        """Turn a connection on, at the end of the order, change the hosts of one that is
        on, which keeps its place, or turn it off.

        Callers must check ``Eligibility`` first; this only validates hosts.
        """
        stored = self._validated(slug, hosts) if enabled else None
        await self._update(slug, stored)

    async def _update(self, slug: str, hosts: list[str] | None) -> None:
        await self._save(self._changed(await self._load(), slug, hosts))


class PersonSandboxUse(_SandboxOptIns):
    """One person's opt-ins, kept by their ``users.id``: a GitHub login can be reassigned."""

    _RECORDS = UserRecords("sandbox_access")

    def __init__(self, user_id: UUID) -> None:
        self.user_id = user_id
        self.key = f"user:{user_id}"

    async def _load(self) -> JsonObject:
        return await self._RECORDS.get(self.key) or {}

    async def _save(self, value: JsonObject) -> None:
        await self._RECORDS.put(self.key, value)

    async def _update(self, slug: str, hosts: list[str] | None) -> None:
        # The record may not exist yet, so a row lock has nothing to hold: lock the key.
        async with postgres.session() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"sandbox_access:{self.key}"},
            )
            value = await self._RECORDS.get(self.key, session=session) or {}
            await self._RECORDS.put(self.key, self._changed(value, slug, hosts), session=session)


class BotSandboxUse(_SandboxOptIns):
    _RECORDS = SettingsRecords("execution")
    KEY = "bot_sandbox_connections"

    async def _load(self) -> JsonObject:
        return await self._RECORDS.get(self.KEY) or {}

    async def _save(self, value: JsonObject) -> None:
        await self._RECORDS.put(self.KEY, value)

    async def _update(self, slug: str, hosts: list[str] | None) -> None:
        async with postgres.session() as session:
            value = await self._RECORDS.lock(self.KEY, session=session)
            await self._RECORDS.put(self.KEY, self._changed(value, slug, hosts), session=session)


class KitConnections(BaseModel):
    """The kit a thread's runs load, as its sandbox's connections need it: every server,
    hidden built-ins included, and the ids of those its connections page leaves out."""

    model_config = ConfigDict(frozen=True)

    servers: tuple[ManagedServer, ...] = ()
    hidden: frozenset[str] = frozenset()

    @classmethod
    async def of(cls, tools: ManagedTools) -> KitConnections:
        """From the cached copy the runs load; raises ``ManagedToolsError`` where it can't
        be read. An unconfigured kit has no connections."""
        if not tools.configured():
            return cls()
        return cls(
            servers=tuple(await tools.kit_servers(with_hidden=True)),
            hidden=frozenset(tools.hidden_builtins),
        )

    def usable(self, enabled: Mapping[str, Sequence[str]]) -> set[str]:
        """The slugs in ``enabled`` whose connection the kit's page still lists and would let
        be turned on now (``Eligibility``)."""
        shown = [
            server for server in self.servers if server.enabled and server.id not in self.hidden
        ]
        return {
            row.slug
            for row in ConnectionRows.of(shown, enabled=enabled)
            if row.sandbox is not None and row.sandbox.enabled and row.sandbox.eligible
        }

    def slugs(self) -> set[str]:
        """Every connection the kit's servers use, hidden and turned-off ones included."""
        return {server.connection_slug for server in self.servers if server.connection_slug}

    def upstream_hosts(self) -> dict[str, frozenset[str] | None]:
        """Each connection's own MCP upstream hosts, normalized. None for a connection with
        custom hosts one of whose servers LMT lists without an upstream URL (LMT hides it
        from a caller who may not read the server), so which hosts it must never answer is
        unknown. A built-in connection answers only Robin's reviewed API hosts, and LMT
        lists its built-in servers without one, so its unknown upstreams don't count."""
        found: dict[str, set[str] | None] = {}
        for server in self.servers:
            slug = server.connection_slug
            if slug is None:
                continue
            host = urlsplit(server.upstream_url).hostname if server.upstream_url else None
            hosts = found.setdefault(slug, set())
            if hosts is None:
                continue
            if host:
                hosts.add(EnabledConnection.normalized(host))
            elif BuiltinHosts.of(slug) is None:
                found[slug] = None
        return {slug: None if hosts is None else frozenset(hosts) for slug, hosts in found.items()}


@dataclass(frozen=True)
class BotProfileConnections:
    """The connections with no MCP server on the bot's page (``ConnectionRows.api_only``):
    those Robin's bot profile holds a credential for, API keys included. Read one by one,
    never by listing the workspace's connections."""

    tools: ManagedTools

    @staticmethod
    def _unlisted(exc: Exception) -> None:
        logger.warning(
            "Could not read the bot profile's connections with no MCP server",
            extra={"error": type(exc).__name__},
        )

    async def _lmt_slugs(self) -> set[str]:
        """The connections of every server LMT lists to the bot, the kit's or not."""
        return {s.connection_slug for s in await self.tools.servers() if s.connection_slug}

    async def rows(
        self, rows: Sequence[ConnectionRow], enabled: Mapping[str, Sequence[str]]
    ) -> list[ConnectionRow]:
        """The bot page's ``rows`` and a row for each connection the profile holds a
        credential for that no server LMT lists uses; ``rows`` alone when Agent Auth or LMT
        can't be read."""
        try:
            lmt = await self._lmt_slugs()
            connections = await AgentAuthDirectory.bot_connections(exclude=lmt)
        except Exception as exc:  # noqa: BLE001
            self._unlisted(exc)
            return list(rows)
        return ConnectionRows.with_api_only(rows, connections, enabled=enabled)

    async def _opted_in(self, wanted: Collection[str]) -> list[AgentAuthConnection]:
        """The connections among ``wanted`` that no server LMT lists uses and the profile
        holds a credential for, each looked up by slug."""
        lmt = await self._lmt_slugs()
        held = await AgentAuthDirectory.held_by_bot()
        found = await asyncio.gather(
            *(AgentAuthDirectory.by_slug(slug) for slug in sorted(set(wanted) - lmt))
        )
        return [c for c in found if c is not None and c.id in held]

    async def usable(
        self, enabled: Mapping[str, Sequence[str]], *, exclude: Collection[str]
    ) -> set[str]:
        """The slugs in ``enabled`` of connections with no MCP server, none in ``exclude``,
        that the bot's page would let be turned on now; none when Agent Auth or LMT can't
        say. Read at most once a minute."""
        wanted = sorted(
            slug
            for slug, hosts in enabled.items()
            if hosts
            and slug not in exclude
            and BuiltinHosts.of(slug) is None
            and not slug.startswith(ConnectionRows.LMT_PREFIXES)
        )
        if not wanted:
            return set()
        key = "bot-profile-connections:" + ",".join(wanted)
        try:
            connections = await cached(
                key, IDS_TTL_SECONDS, lambda: self._opted_in(wanted), serve_stale=False
            )
        except Exception as exc:  # noqa: BLE001
            self._unlisted(exc)
            return set()
        return {
            row.slug
            for row in ConnectionRows.with_api_only([], connections, enabled=enabled)
            if row.sandbox is not None and row.sandbox.enabled and row.sandbox.eligible
        }


@dataclass(frozen=True)
class SandboxOwner:
    """Whose opt-ins and kit a thread's sandbox uses."""

    kind: Literal["person", "bot"]
    opt_ins: _SandboxOptIns
    tools: ManagedTools

    @classmethod
    async def of(cls, metadata: Mapping[str, object]) -> SandboxOwner | None:
        """A personal thread's owner as it pins them by ``users.id``, never by its mutable
        ``owner_login``; Robin's bot for any other thread. None for a personal thread that
        pins no one Robin knows."""
        if not personal_thread(metadata):
            return cls("bot", BotSandboxUse(), BotTools())
        owner_id = ThreadMetadata.model_validate(dict(metadata)).owner_user_id
        user = await User.get(owner_id) if owner_id is not None else None
        if user is None:
            return None
        # The kit as the owner's runs read it: by their GitHub login now, their id without one.
        login = user.github_login or f"user:{user.id}"
        return cls("person", PersonSandboxUse(user.id), PersonalTools(login))


class ThreadConnections:
    @classmethod
    async def for_sandbox(cls, metadata: Mapping[str, object]) -> list[EnabledConnection]:
        """``of`` for the thread whose sandbox this is, with its owner's opt-ins and the kit
        its runs load, and for a shared thread the bot profile's connections with no MCP
        server; none when they can't be worked out, the kit's included, or the owner of a
        personal thread has no LangSmith sign-in. A person's opt-in for anything but a kit
        server never answers."""
        owner: SandboxOwner | None = None
        try:
            owner = await SandboxOwner.of(metadata)
            if owner is None:
                return []
            kit = await KitConnections.of(owner.tools)
            enabled = await owner.opt_ins.enabled()
            api_only: set[str] = set()
            if owner.kind == "bot":
                api_only = await BotProfileConnections(owner.tools).usable(
                    enabled, exclude=kit.slugs()
                )
            return cls.of(owner.kind, enabled, kit, api_only=api_only)
        except LangSmithNotConnected:
            logger.info("A personal thread's owner has no LangSmith sign-in for connections")
        except ManagedToolsError as exc:
            if owner is None or owner.kind != "bot" or exc.status not in _REFUSED:
                logger.warning("Could not work out a sandbox's connections", exc_info=True)
            else:
                logger.warning(
                    "bot key cannot list managed-tools servers (mcp-servers:read); "
                    "shared sandboxes get no connections",
                    extra={"status": exc.status},
                )
        except Exception:
            logger.warning("Could not work out a sandbox's connections", exc_info=True)
        return []

    @classmethod
    def of(
        cls,
        owner: Literal["person", "bot"],
        enabled: Mapping[str, Sequence[str]],
        kit: KitConnections,
        *,
        api_only: Collection[str] = (),
    ) -> list[EnabledConnection]:
        """The connections among ``enabled`` (an owner's opt-ins) a thread's sandbox may use,
        in enable order: those the kit's page still lists and allows, and the ``api_only``
        ones (``BotProfileConnections.usable``) no kit server uses. Hosts that another path
        already answers for (GitHub, the tool channel, the connection's own MCP upstreams)
        are dropped when listed exactly; a wildcard covering one is kept and refused by
        ``answering`` instead. A connection whose MCP upstreams are unknown answers
        nothing."""
        usable = kit.usable(enabled) | (set(api_only) - kit.slugs())
        upstreams = kit.upstream_hosts()
        found: list[EnabledConnection] = []
        for slug, stored in enabled.items():
            own = upstreams.get(slug, frozenset())
            if slug not in usable or own is None:
                continue
            connection = cls._connection(slug, stored, owner, cls.never(own))
            if connection is not None:
                found.append(connection)
        return found

    @staticmethod
    def never(own: frozenset[str]) -> frozenset[str]:
        """The normalized hosts a connection whose MCP upstreams are ``own`` never answers."""
        shared = {EnabledConnection.normalized(host) for host in CallbackHosts.shared()}
        return frozenset(shared | own)

    @staticmethod
    def _connection(
        slug: str, stored: Sequence[str], owner: Literal["person", "bot"], never: frozenset[str]
    ) -> EnabledConnection | None:
        builtin = BuiltinHosts.of(slug)
        if builtin is not None:
            patterns = builtin.hosts
        else:
            patterns = ()
            for raw in stored:
                try:
                    patterns += (HostPattern.parse(raw),)
                except ValueError:
                    continue
        hosts = tuple(p for p in patterns if p.is_wildcard or p not in never)
        if not hosts:
            return None
        return EnabledConnection(
            slug=slug,
            hosts=hosts,
            header=builtin.header if builtin else "Authorization",
            scheme=builtin.scheme if builtin else "Bearer",
            env_var=builtin.env_var if builtin else None,
            owner=owner,
            never=never,
        )

    @classmethod
    def answering(
        cls, connections: Sequence[EnabledConnection], host: str
    ) -> EnabledConnection | None:
        """The connection that answers ``host``: the most specific matching pattern, ties to
        the earlier-enabled. A connection never answers a host in its own ``never``."""
        target = EnabledConnection.normalized(host)
        best: tuple[tuple[int, int], EnabledConnection] | None = None
        for connection in connections:
            if target in connection.never:
                continue
            for pattern in connection.hosts:
                if pattern.matches(host) and (best is None or pattern.specificity > best[0]):
                    best = (pattern.specificity, connection)
        return best[1] if best else None
