"""Prepare and record Robin runs that smith-go submits to MDA."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, JsonValue

from openswe.mda_channels.auth import require_mda_channel
from openswe.threads.principals import Principal
from openswe.threads.proxy import ThreadSend
from openswe.threads.runs_api import SdkRun
from openswe.threads.store import THREADS
from openswe.users import User

langsmith_channel_router = APIRouter(
    prefix="/v1/langsmith",
    dependencies=[Depends(require_mda_channel)],
    include_in_schema=False,
)


class LangSmithThreadRequest(BaseModel):
    """The user, workspace and thread smith-go authorized, with the thread's metadata as
    smith-go read it from MDA."""

    ls_user_id: UUID
    tenant_id: UUID
    thread_id: UUID
    thread_metadata: dict[str, JsonValue]

    def assert_in_tenant(self) -> None:
        if self.thread_metadata.get("tenant_id") != str(self.tenant_id):
            raise HTTPException(404, "thread not found")

    async def user(self) -> User:
        user = await User.for_identity("langsmith", str(self.ls_user_id))
        if user is None:
            raise HTTPException(403, "Sign in to Robin with LangSmith before using its threads")
        return user


class PrepareRunPayload(SdkRun, LangSmithThreadRequest):
    """A run request for a thread smith-go authorized."""


class RunStarted(LangSmithThreadRequest):
    """A run smith-go created on MDA from a prepared payload."""

    run_id: UUID
    thread_metadata_update: dict[str, JsonValue]


@langsmith_channel_router.post("/run-payloads")
async def prepare_run_payload(body: PrepareRunPayload, response: Response) -> dict[str, JsonValue]:
    """Return the body for MDA's POST /threads/{thread_id}/runs, as ``run``, and the thread
    metadata update to send to /runs-started once MDA accepts it."""
    if body.command is not None or body.checkpoint is not None:
        raise HTTPException(422, "run payloads start a new message at the thread head")
    user = await body.user()
    principal = Principal.of_login(user.session_login, user.email)
    payload = await ThreadSend(
        str(body.thread_id), principal, body.start(), creates=False
    ).prepare_run_payload(
        body.thread_metadata, tenant_id=body.tenant_id, ls_user_id=body.ls_user_id
    )
    response.headers["Cache-Control"] = "no-store"
    return payload


@langsmith_channel_router.post("/runs-started", status_code=204)
async def record_started_run(body: RunStarted) -> Response:
    """Index the thread if Robin has not yet, save the run's metadata update and mark the
    thread busy with the run."""
    body.assert_in_tenant()
    await THREADS.record_started_run(
        str(body.thread_id),
        str(body.run_id),
        thread_metadata=body.thread_metadata,
        update=body.thread_metadata_update,
    )
    return Response(status_code=204)
