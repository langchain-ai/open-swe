from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import httpx2
import pytest

from openswe.mcp import transport as mcp_transport
from openswe.utils.http_pool import close_pool


async def test_public_address_is_pinned_and_tls_hostname_preserved(monkeypatch):
    monkeypatch.setattr(
        mcp_transport,
        "resolve_and_validate",
        lambda url: (
            "example.com",
            ["93.184.216.34"],
        ),
    )
    seen = []

    async def remote(request):
        seen.append(request)
        return httpx2.Response(200)

    transport = mcp_transport.MCPTransport("https://example.com/mcp")
    await transport._transport.aclose()
    transport._transport = httpx2.MockTransport(remote)
    async with httpx2.AsyncClient(transport=transport) as client:
        await client.post("https://example.com/mcp", headers={"Authorization": "test-key"})
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["Host"] == "example.com"
    assert seen[0].extensions["sni_hostname"] == "example.com"


@pytest.mark.parametrize("url", ["http://example.com/mcp", "https://other.example/mcp"])
async def test_server_cannot_redirect_credentials_to_another_origin(url):
    async with mcp_transport.mcp_http_client("https://example.com/mcp") as client:
        with pytest.raises(ValueError, match="configured HTTPS origin"):
            await client.get(url)
        assert client.follow_redirects is False


async def test_private_or_unresolved_address_is_blocked(monkeypatch):
    def reject(url: str) -> tuple[str, list[str]]:
        raise mcp_transport.UnsafeUrlError(url, "blocked")

    monkeypatch.setattr(mcp_transport, "resolve_and_validate", reject)
    async with mcp_transport.mcp_http_client("https://example.com/mcp") as client:
        with pytest.raises(ValueError, match="public addresses"):
            await client.get("https://example.com/mcp")


async def test_connection_failure_tries_next_validated_address(monkeypatch):
    addresses = [
        "2606:4700:4700::1111",
        "93.184.216.34",
    ]
    monkeypatch.setattr(
        mcp_transport, "resolve_and_validate", lambda url: ("example.com", addresses)
    )
    seen = []

    async def remote(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            raise httpx2.ConnectError("IPv6 unavailable")
        return httpx2.Response(200)

    transport = mcp_transport.MCPTransport("https://example.com/mcp")
    await transport._transport.aclose()
    transport._transport = httpx2.MockTransport(remote)
    async with httpx2.AsyncClient(transport=transport) as client:
        assert (await client.get("https://example.com/mcp")).status_code == 200
    assert seen == ["2606:4700:4700::1111", "93.184.216.34"]


async def test_only_the_configured_origin_reuses_connections_across_clients(monkeypatch):
    monkeypatch.setenv("LANGSMITH_CONNECTION_URL", "https://smith.example")
    resolve = Mock(side_effect=lambda url: (urlsplit(url).hostname, ["93.184.216.34"]))
    monkeypatch.setattr(mcp_transport, "resolve_and_validate", resolve)
    requests = []
    pools = []

    def respond(request):
        requests.append(request)
        return httpx2.Response(200, headers={"Set-Cookie": "caller=alice"})

    def pool(**kwargs):
        assert kwargs["trust_env"] is False
        transport = httpx2.MockTransport(respond)
        transport.aclose = AsyncMock()
        pools.append(transport)
        return transport

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", pool)
    url = "https://smith.example/mcp"
    async with mcp_transport.mcp_http_client(url, {"Authorization": "alice"}) as first:
        await first.post(url)
    async with mcp_transport.mcp_http_client(url, {"Authorization": "bob"}) as second:
        await second.post(url)
    assert resolve.call_count == 2
    assert len(pools) == 1
    pools[0].aclose.assert_not_awaited()
    assert [request.headers["Authorization"] for request in requests] == ["alice", "bob"]
    assert "Cookie" not in requests[1].headers
    assert requests[1].url.host == "93.184.216.34"
    assert requests[1].extensions["sni_hostname"] == "smith.example"

    # Even when DNS returns the same IP these clients have their own transports.
    for other in ("https://other.example/mcp", "https://smith.example:8443/mcp"):
        async with mcp_transport.mcp_http_client(other) as client:
            await client.post(other)
    assert len(pools) == 3
    for isolated in pools[1:]:
        isolated.aclose.assert_awaited_once()
    await close_pool()
    pools[0].aclose.assert_awaited_once()
