"""Public HTTPS transport for the remote MCP servers the backend calls."""

import asyncio
from urllib.parse import urlsplit

import httpx2

from openswe.dashboard.langsmith_oauth import langsmith_issuer
from openswe.utils.http_pool import pooled_transport
from openswe.utils.url_safety import UnsafeUrlError, pinned_url, resolve_and_validate


class MCPDiscoveryError(ValueError):
    """A failure whose message we wrote, so it is safe to show the person configuring the MCP."""


class MCPCredentialMissing(Exception):
    """A managed tools route refused a call for a credential its caller has not connected;
    ``admin_only`` when only a workspace admin can connect it (the caller is a profile)."""

    def __init__(self, *, admin_only: bool) -> None:
        super().__init__("Managed tools credential missing")
        self.admin_only = admin_only


class MCPTransport(httpx2.AsyncBaseTransport):
    def __init__(self, url: str) -> None:
        parsed = urlsplit(url)
        self._origin = (parsed.scheme, parsed.hostname, parsed.port or 443)
        # The pool sees a pinned IP, so two hosts on the same IP must never share
        # it. Only keep connections for the deployment's fixed LangSmith origin.
        issuer = urlsplit(langsmith_issuer())
        self._transport: httpx2.AsyncBaseTransport
        if parsed.scheme == "https" and self._origin == (
            issuer.scheme,
            issuer.hostname,
            issuer.port or 443,
        ):
            self._transport = pooled_transport(
                f"mcp:{issuer.hostname}:{issuer.port or 443}", trust_env=False
            )
        else:
            self._transport = httpx2.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        parsed = urlsplit(url)
        if (
            parsed.scheme,
            parsed.hostname,
            parsed.port or 443,
        ) != self._origin or parsed.scheme != "https":
            raise MCPDiscoveryError("MCP requests must stay on the configured HTTPS origin")
        try:
            hostname, public_ips = await asyncio.to_thread(resolve_and_validate, url)
        except UnsafeUrlError as exc:
            raise MCPDiscoveryError("MCP server must resolve only to public addresses") from exc
        # Pin the checked address so a second DNS lookup cannot reach a private host.
        headers = request.headers.copy()
        headers["Host"] = parsed.netloc
        for index, address in enumerate(public_ips):
            pinned = httpx2.Request(
                request.method,
                pinned_url(url, address),
                headers=headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": hostname},
            )
            try:
                return await self._transport.handle_async_request(pinned)
            except httpx2.ConnectError, httpx2.ConnectTimeout:
                if index == len(public_ips) - 1:
                    raise
        raise httpx2.ConnectError("MCP server has no public addresses")

    async def aclose(self) -> None:
        await self._transport.aclose()


def mcp_http_client(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    follow_redirects: bool = False,  # noqa: ARG001
) -> httpx2.AsyncClient:
    """Synchronous factory required by the MCP client; all network I/O is async.

    FastMCP asks for redirects, but they stay off so every request is origin-checked.
    """
    return httpx2.AsyncClient(
        headers=headers,
        timeout=timeout or httpx2.Timeout(30),
        auth=auth,
        transport=MCPTransport(url),
        follow_redirects=False,
        trust_env=False,
    )
