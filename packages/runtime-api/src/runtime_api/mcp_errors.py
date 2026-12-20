"""Credential-free classification and logging for failed MCP tool calls.

Both the backend and MDA run MCP tools through ``httpx2`` and ``StreamableHTTPTransport``.
``StreamableHTTPTransport`` converts bare non-2xx POST replies (such as a gateway 429 or
503 without a JSON-RPC error body) into a generic JSON-RPC ``INTERNAL_ERROR`` (-32603).
``McpCallFailure`` records the HTTP status on failed POST responses without reading the
body or copying headers, URLs, or credentials, so both sides give the model and logs the
real cause.
"""

from collections.abc import Iterator
from typing import Final

import httpx2

# Mirrors mcp.types.REQUEST_TIMEOUT without adding mcp as a runtime_api dependency.
_MCP_REQUEST_TIMEOUT: Final = -32001


class McpCallFailure:
    """Per-call HTTP status observer and credential-safe failure classifier."""

    def __init__(self) -> None:
        self.http_status: int | None = None
        self.had_session: bool = False

    async def record_response(self, response: httpx2.Response) -> None:
        """Remember the HTTP status of a failed POST; clear it once a later POST succeeds."""
        if response.request.method != "POST":
            return
        if response.status_code >= 400:
            self.http_status = response.status_code
            self.had_session = "mcp-session-id" in response.request.headers
        elif 200 <= response.status_code < 300:
            self.http_status = None
            self.had_session = False

    @staticmethod
    def iter_causes(error: BaseException) -> Iterator[BaseException]:
        """Yield ``error`` and every exception reachable via groups, ``__cause__``, and ``__context__``."""
        pending: list[BaseException] = [error]
        seen: set[int] = set()
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            yield current
            if isinstance(current, BaseExceptionGroup):
                pending.extend(reversed(current.exceptions))
            if current.__context__ is not None:
                pending.append(current.__context__)
            if current.__cause__ is not None:
                pending.append(current.__cause__)

    @staticmethod
    def cause_type(error: BaseException) -> str | None:
        """The class name of what ``error`` was raised over, never its message."""
        cause = error.__cause__ or error.__context__
        if cause is None and isinstance(error, BaseExceptionGroup) and error.exceptions:
            cause = error.exceptions[0]
        while isinstance(cause, BaseExceptionGroup) and cause.exceptions:
            cause = cause.exceptions[0]
        return None if cause is None else type(cause).__name__

    def log_fields(
        self, error: BaseException, *, mcp_name: str, tool_name: str
    ) -> dict[str, str | int | None]:
        """Structured warning fields without exception text, URLs, or headers."""
        fields: dict[str, str | int | None] = {
            "mcp_name": mcp_name,
            "tool_name": tool_name,
            "error_type": type(error).__name__,
            "cause_type": self.cause_type(error),
        }
        status_code = self.http_status
        if status_code is None:
            for current in self.iter_causes(error):
                if isinstance(current, httpx2.HTTPStatusError):
                    status_code = current.response.status_code
                    break
        if status_code is not None:
            fields["http_status"] = status_code
        return fields

    def message(
        self,
        error: BaseException,
        *,
        timeout_seconds: float,
        mcp_error_type: type[BaseException] | None = None,
    ) -> str:
        """What the model should do about a failed call, without echoing request details."""
        connect_timeout = False
        timeout = False
        status_code: int | None = None
        had_session = False
        mcp_code: int | None = None
        network_error = False
        protocol_error = False
        for current in self.iter_causes(error):
            if isinstance(current, (httpx2.ConnectTimeout, httpx2.PoolTimeout)):
                connect_timeout = True
            elif isinstance(current, (TimeoutError, httpx2.TimeoutException)):
                timeout = True
            elif isinstance(current, httpx2.HTTPStatusError) and status_code is None:
                status_code = current.response.status_code
                request = getattr(current, "request", None)
                if request is not None:
                    had_session = "mcp-session-id" in request.headers
            elif (
                mcp_error_type is not None
                and isinstance(current, mcp_error_type)
                and mcp_code is None
            ):
                code = getattr(current, "code", None)
                if isinstance(code, int):
                    mcp_code = code
            elif isinstance(current, httpx2.NetworkError):
                network_error = True
            elif isinstance(current, httpx2.RemoteProtocolError):
                protocol_error = True
        if status_code is None:
            status_code = self.http_status
            had_session = self.had_session
        if connect_timeout:
            return (
                "Could not reach the MCP server; connection timed out. "
                "Check network connectivity and retry."
            )
        if timeout:
            return (
                f"MCP call timed out after {timeout_seconds:g}s; the server did not respond in "
                "time. Try a narrower query or retry."
            )
        if status_code is not None and (
            status_code in (401, 403, 404, 429) or status_code >= 500 or mcp_code is None
        ):
            if status_code == 429:
                return (
                    "MCP call failed (HTTP 429): rate limited; wait and retry with fewer "
                    "parallel calls."
                )
            if status_code in (401, 403):
                return (
                    f"MCP call failed (HTTP {status_code}); check its connection and credentials."
                )
            if status_code == 404:
                if had_session:
                    return (
                        "MCP call failed (HTTP 404): session expired. The call may have already "
                        "completed, so verify its outcome before retrying."
                    )
                return "MCP call failed (HTTP 404); check the MCP server URL."
            if status_code >= 500:
                return f"MCP call failed (HTTP {status_code}); server error, retry shortly."
            return f"MCP call failed (HTTP {status_code}); check the MCP server availability."
        if mcp_code == _MCP_REQUEST_TIMEOUT:
            return (
                "MCP call timed out on the server; it may still be running, so verify before "
                "retrying or try a narrower query."
            )
        if mcp_code is not None:
            return f"MCP server returned error {mcp_code}."
        if network_error:
            return "Could not reach the MCP server; check network connectivity and retry."
        if protocol_error:
            return "The MCP server sent an invalid HTTP response; retry or check the server."
        return "MCP call failed; retry or check the MCP server connection."
