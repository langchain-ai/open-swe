"""The route LangSmith's sandbox proxy calls back for a request's credentials.

Kept apart from ``proxy_callback`` so the web app serves it without importing the agent
stack that answering pulls in.
"""

import json
from datetime import datetime

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from langsmith.sandbox import CALLBACK_SIGNATURE_HEADER
from pydantic import BaseModel

from openswe.sandboxes.tool_access import PROXY_CALLBACK_PATH

router = APIRouter(prefix=PROXY_CALLBACK_PATH, tags=["sandbox-proxy-callback"])


class ProxyCallbackAnswer(BaseModel):
    """What LangSmith's proxy adds to the request, as its callback client reads it."""

    headers: dict[str, str] = {}
    # When the credential in ``headers`` expires; None where it carries none.
    expires_at: datetime | None = None


class ProxyCallbackDenial(Exception):
    """A refusal LangSmith's proxy answers the sandbox's request with: ``status`` (4xx),
    ``headers`` and a JSON ``{"message": ...}`` body, which ``gh`` prints as the error. A proxy
    without denial support blocks the request with an opaque ``502 callback resolution failed``
    instead. Everything in it is shown to the sandbox, so it carries no credential."""

    def __init__(self, status: int, message: str, *, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}

    def response(self) -> JSONResponse:
        """The callback answer that asks the proxy for the denial: the same 4xx status, with
        a body holding only ``deny``."""
        deny = {
            "status": self.status,
            "headers": {"Content-Type": "application/json", **self.headers},
            "body": json.dumps({"message": self.message}),
        }
        return JSONResponse({"deny": deny}, status_code=self.status)


@router.post("", include_in_schema=False, response_model=ProxyCallbackAnswer)
async def sandbox_proxy_callback(request: Request) -> ProxyCallbackAnswer | Response:
    """LangSmith's proxy asking for the headers of a request a sandbox makes."""
    from openswe.sandboxes.proxy_callback import SandboxProxyCallback

    try:
        return await SandboxProxyCallback.answer(
            await request.body(), request.headers.get(CALLBACK_SIGNATURE_HEADER)
        )
    except ProxyCallbackDenial as denial:
        return denial.response()
