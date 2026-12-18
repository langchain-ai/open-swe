"""Sandbox HTTP host patterns, the hosts Robin's built-in connections answer for, and the
hosts the sandbox proxy callback answers another way."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, Self
from urllib.parse import urlsplit

from publicsuffixlist import PublicSuffixList
from runtime_api.sandbox_proxy import GITHUB_PROXY_RULES

from openswe.sandboxes.tool_access import tools_base_url


class HostPattern(str):
    """A bare hostname, or ``*.`` plus a domain that is registrable under the ICANN suffix list."""

    _LABEL: ClassVar[re.Pattern[str]] = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
    _MAX_LENGTH: ClassVar[int] = 253
    _ICANN: ClassVar[PublicSuffixList] = PublicSuffixList(only_icann=True)

    def __new__(cls, raw: str) -> Self:
        host = raw.lower().removesuffix(".")
        wildcard = host.startswith("*.")
        domain = host.removeprefix("*.")
        cls._check_shape(raw, domain)
        if wildcard and not cls._ICANN.is_private(domain, accept_unknown=False):
            raise ValueError(
                f"{raw!r}: wildcard would cover a public suffix; "
                "a wildcard must sit under a registrable domain such as *.example.com"
            )
        return super().__new__(cls, host)

    @classmethod
    def _check_shape(cls, raw: str, domain: str) -> None:
        if "://" in domain:
            raise ValueError(f"{raw!r}: give a hostname, not a URL")
        for char, what in (("/", "a path"), (":", "a port")):
            if char in domain:
                raise ValueError(f"{raw!r}: a host pattern cannot contain {what}")
        if any(c.isspace() for c in domain):
            raise ValueError(f"{raw!r}: a host pattern cannot contain whitespace")
        if "*" in domain:
            raise ValueError(f"{raw!r}: '*' is only allowed as a leading '*.'")
        labels = domain.split(".")
        if len(domain) > cls._MAX_LENGTH:
            raise ValueError(f"{raw!r}: longer than {cls._MAX_LENGTH} characters")
        if not domain or not all(cls._LABEL.fullmatch(label) for label in labels):
            raise ValueError(f"{raw!r}: not a valid hostname (empty or malformed label)")

    @classmethod
    def parse(cls, raw: str) -> Self:
        return cls(raw)

    @property
    def is_wildcard(self) -> bool:
        return self.startswith("*.")

    @property
    def domain(self) -> str:
        return self.removeprefix("*.")

    def matches(self, host: str) -> bool:
        """Whether ``host`` is covered; it must be a bare hostname, so a host with a port never matches."""
        candidate = host.lower().removesuffix(".")
        if self.is_wildcard:
            prefix = candidate.removesuffix("." + self.domain)
            return prefix != candidate and all(prefix.split("."))
        return candidate == self

    def overlaps(self, raw: str) -> bool:
        """Whether some host matches both this pattern and ``raw``; a ``raw`` that is no
        host pattern (an IP address, say) only by being this host."""
        try:
            other = HostPattern(raw)
        except ValueError:
            return self == raw.lower().removesuffix(".")
        if not self.is_wildcard:
            return other.matches(self) if other.is_wildcard else self == other
        if not other.is_wildcard:
            return self.matches(other)
        a, b = self.domain, other.domain
        return a == b or a.endswith("." + b) or b.endswith("." + a)

    def covers(self, other: HostPattern) -> bool:
        """Whether every host ``other`` matches, this pattern matches too."""
        return self == other or (self.is_wildcard and self.matches(other))

    @property
    def specificity(self) -> tuple[int, int]:
        """Larger is more specific: exact before wildcard, then more labels."""
        return (0 if self.is_wildcard else 1, self.domain.count(".") + 1)


@dataclass(frozen=True)
class Builtin:
    hosts: tuple[HostPattern, ...]
    header: str = "Authorization"
    scheme: str = "Bearer"
    env_var: str | None = None


class BuiltinHosts:
    _BY_SLUG: ClassVar[dict[str, Builtin]] = {
        "langsmith-google": Builtin(
            hosts=tuple(
                HostPattern(f"{sub}.googleapis.com")
                for sub in ("gmail", "www", "sheets", "docs", "slides", "people")
            )
        ),
        "langsmith-microsoft": Builtin(hosts=(HostPattern("graph.microsoft.com"),)),
        "langsmith-salesforce": Builtin(hosts=(HostPattern("*.my.salesforce.com"),)),
        "langsmith-linear": Builtin(
            hosts=(HostPattern("api.linear.app"),), env_var="LINEAR_API_KEY"
        ),
        "langsmith-linkedin": Builtin(hosts=(HostPattern("api.linkedin.com"),)),
        # Modal's OAuth connection (us-prod robin_managed_tools.tf), which its MCP server
        # in the people kit uses too. The modal CLI and SDK send an access token as-is in
        # x-modal-access-token over gRPC; MODAL_ACCESS_TOKEN makes them send the
        # placeholder the callback replaces.
        "modal": Builtin(
            hosts=(HostPattern("api.modal.com"),),
            header="x-modal-access-token",
            scheme="",
            env_var="MODAL_ACCESS_TOKEN",
        ),
    }

    @classmethod
    def of(cls, slug: str) -> Builtin | None:
        return cls._BY_SLUG.get(slug)


class EnvPlaceholders:
    _BY_HOST: ClassVar[dict[str, str]] = {
        "api.notion.com": "NOTION_API_TOKEN",
        "api.linear.app": "LINEAR_API_KEY",
    }
    VALUE: ClassVar[str] = "proxy-injected"

    @classmethod
    def for_hosts(cls, hosts: Sequence[HostPattern]) -> dict[str, str]:
        return {
            env: cls.VALUE
            for host, env in cls._BY_HOST.items()
            if any(pattern.matches(host) for pattern in hosts)
        }


class CallbackHosts:
    @staticmethod
    def shared() -> list[str]:
        """The hosts the sandbox proxy callback answers for GitHub and, where the backend has
        one, the tool channel: no connection answers them."""
        hosts = [host for rule in GITHUB_PROXY_RULES for host in rule.hosts]
        tools = tools_base_url()
        tools_host = urlsplit(tools).hostname if tools else None
        return [*hosts, *([tools_host] if tools_host else [])]
