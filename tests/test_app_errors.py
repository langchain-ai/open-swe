"""The status codes Robin's app answers for failures raised below its routes."""

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from openswe.api import app as app_module
from openswe.sandboxes.providers.registry import SandboxCommandUnconfirmed


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ClientDisconnect(), 499),
        (SandboxCommandUnconfirmed("Sandbox did not confirm command"), 503),
    ],
    ids=["client-disconnect", "sandbox-unconfirmed"],
)
def test_app_answers_failures_the_caller_or_sandbox_caused_without_a_500(
    error: Exception, status: int
) -> None:
    app = app_module.create_app()

    async def fail() -> None:
        raise error

    app.router.routes.insert(0, APIRoute("/fails", fail))

    response = TestClient(app, raise_server_exceptions=False).get("/fails")

    assert response.status_code == status
