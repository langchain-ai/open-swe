"""User storage for private interactive threads."""

import asyncio
import base64
import logging
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Final
from uuid import UUID, uuid7

import httpx2
from langsmith.sandbox import AsyncSandbox, CommandTimeoutError
from pydantic import BaseModel, ConfigDict

from openswe.config import ENV
from openswe.dashboard.profiles import get_profile
from openswe.sandboxes.personal_access import personal_thread
from openswe.sandboxes.providers.langsmith import get_async_sandbox_client
from openswe.sandboxes.providers.langsmith_api import SandboxAPI
from openswe.source_context import SourceContext
from openswe.tasks.schemas import ThreadMetadata
from openswe.threads import index
from openswe.threads.index import MDA_TENANT_KEY
from openswe.threads.store import THREADS
from openswe.threads.summary import thread_is_unlisted
from openswe.users.records import UserRecords
from openswe.utils.langsmith import resolve_tenant_id

logger = logging.getLogger(__name__)
_SCRIPT_TIMEOUT = 90
_RECORDS = UserRecords("user-mount")
_SCRIPTS = Path(__file__).with_name("nfs")
_GONE: Final = frozenset({"failed", "deleting"})


class _Opted(BaseModel):
    model_config = ConfigDict(extra="ignore")

    experimental_user_files: bool | None = None


class Resource(BaseModel):
    id: UUID


class Attachment(BaseModel):
    volume_id: UUID
    mount_path: str
    read_only: bool


class Filer(Resource):
    status: str = ""
    volumes: list[Attachment]

    @property
    def hostname(self) -> str:
        label = base64.b32encode(self.id.bytes).decode().rstrip("=").lower()
        return f"sb-{label}.sandbox.internal"


def eligible(raw: Mapping[str, object]) -> bool:
    """Only the owner can steer a sandbox with access to their files."""
    return (
        raw.get("visibility") == "private"
        and personal_thread(raw)
        and raw.get("source") in ("dashboard", "web", "slack")
        and not SourceContext.from_metadata(raw).is_shared_slack(raw.get("source"))
        and raw.get("thread_category") == "interactive"
        and raw.get("trigger_kind") == "user"
        and not thread_is_unlisted(raw)
        and not raw.get("provisional_visibility")
        and not raw.get("relayed_thread")
        and not raw.get("task_id")
        and not raw.get("sandbox_host_thread_id")
        and raw.get("sandbox_owner") != "external"
    )


@dataclass(frozen=True)
class UserMount:
    owner: UUID
    tenant: UUID
    api: SandboxAPI

    @staticmethod
    async def for_new_thread(raw: Mapping[str, object]) -> UUID | None:
        """Record consent at creation, including Slack DMs whose visibility is still provisional."""
        slack_stub = (
            raw.get("source") == "slack"
            and raw.get("provisional_visibility") is True
            and raw.get("visibility") == "private"
            and raw.get("owner_type") == "user"
        )
        if not (slack_stub or eligible(raw)):
            return None
        owner = ThreadMetadata.model_validate(raw).owner_user_id
        if owner is None:
            return None
        profile = await get_profile(f"user:{owner}")
        return owner if profile and _Opted.model_validate(profile).experimental_user_files else None

    @classmethod
    async def attach(cls, thread_id: str, sandbox_id: str) -> None:
        """Pin the authorized scope before granting the sandbox access."""
        current = await THREADS.get(thread_id, fresh=True)
        if current is None:
            raise PermissionError("Thread not found")
        mount = await cls.for_binding(current.metadata, sandbox_id)
        if "user_mount_scope" not in current.metadata:
            saved = await index.pin_user_mount(thread_id, mount.scope, sandbox_id)
            if saved is None:
                raise PermissionError("Could not pin user mount scope")
            mount = await cls.for_binding(saved.metadata, sandbox_id)
        filer = await mount.serve(thread_id)
        await mount.connect(thread_id, sandbox_id, filer)

    @classmethod
    async def for_binding(cls, raw: Mapping[str, object], sandbox_id: str) -> UserMount:
        thread = ThreadMetadata.model_validate(raw)
        if not (
            eligible(raw)
            and thread.owner_user_id is not None
            and thread.sandbox_owner == "mda"
            and thread.sandbox_id == sandbox_id
        ):
            raise PermissionError("User mount requires a private owner-bound sandbox")
        if "user_mount_scope" not in raw and raw.get("user_files_owner") != str(
            thread.owner_user_id
        ):
            raise PermissionError("User files were not enabled for this owner at creation")
        tenant = raw.get(MDA_TENANT_KEY)
        if tenant is None:
            tenant = ENV.MDA_WORKSPACE_ID.optional() or await resolve_tenant_id()
        mount = cls(thread.owner_user_id, UUID(str(tenant)), SandboxAPI.from_env())
        if raw.get("user_mount_scope", mount.scope) != mount.scope:
            raise PermissionError("User mount scope changed")
        return mount

    @property
    def scope(self) -> str:
        return f"{self.tenant}:{self.owner}"

    @property
    def subject(self) -> str:
        return f"user:{self.owner}"

    async def ensure(self, collection: str, options: dict[str, object]) -> UUID:
        """Only adopt IDs returned by our own creates, never trust a workspace name."""
        if (recorded := await self.recorded(collection)) is not None:
            return recorded
        key = f"{self.tenant}:{collection}"
        intent = f"{key}:intent"
        await _RECORDS.add(self.subject, {"id": str(uuid7())}, intent)
        token = Resource.model_validate(await _RECORDS.get(self.subject, intent)).id
        try:
            response = await self.api.request(
                "POST",
                f"/{collection}",
                json={**options, "name": f"robin-nfs-{token.hex}"},
                timeout=120,
            )
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            for delay in (1, 2, 4, 8, 16, 32):
                await asyncio.sleep(delay)
                saved = await _RECORDS.get(self.subject, key)
                if saved is not None:
                    return Resource.model_validate(saved).id
            raise
        resource = Resource.model_validate(response.json())
        await _RECORDS.add(self.subject, {"id": str(resource.id)}, key)
        return resource.id

    async def recorded(self, collection: str) -> UUID | None:
        saved = await _RECORDS.get(self.subject, f"{self.tenant}:{collection}")
        return None if saved is None else Resource.model_validate(saved).id

    async def forget(self, collection: str, resource: UUID) -> None:
        """Delete a dead resource and its record, unless a replacement is already recorded."""
        try:
            await self.api.request("DELETE", f"/{collection}/{resource}", timeout=30)
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
        key = f"{self.tenant}:{collection}"
        if await _RECORDS.discard(self.subject, {"id": str(resource)}, key):
            await _RECORDS.delete(self.subject, f"{key}:intent")

    async def filer(self) -> Filer:
        """The owner's filer on the default rootfs, whose build installs the NFS server tools.

        That build is `smith-go/sandboxes/rootfs/Dockerfile`. One LangSmith gave up on is
        replaced, keeping its volume.
        """
        volume = await self.ensure("volumes", {"size_bytes": 10 * 1024**3})
        for _ in range(2):
            box = await self.ensure(
                "boxes",
                {
                    "vcpus": 1,
                    "mem_bytes": 2 * 1024**3,
                    "idle_ttl_seconds": 0,
                    "delete_after_stop_seconds": 0,
                    "preserve_memory_on_stop": True,
                    "volumes": [{"volume": str(volume), "mount_path": "/mnt/data"}],
                },
            )
            try:
                response = await self.api.request("GET", f"/boxes/{box}", timeout=15)
            except httpx2.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
            else:
                filer = Filer.model_validate(response.json())
                if filer.status not in _GONE:
                    break
            await self.forget("boxes", box)
        else:
            raise RuntimeError("Replacement filer is unavailable")
        if filer.id != box or filer.volumes != [
            Attachment(volume_id=volume, mount_path="/mnt/data", read_only=False)
        ]:
            raise PermissionError("Unexpected filer volume binding")
        return filer

    async def serve(self, thread_id: str) -> Filer:
        """The owner's filer, booted and exporting their volume."""
        filer = await self.filer()
        async with get_async_sandbox_client() as client:
            server = await client.get_sandbox(name=str(filer.id))
            if server.status == "provisioning":
                server = await client.wait_for_sandbox(str(filer.id))
            if str(server.id) != str(filer.id):
                raise PermissionError("Unexpected filer identity")
            await self.run(thread_id, server, "filer.sh")
        return filer

    async def connect(self, thread_id: str, sandbox_id: str, filer: Filer) -> None:
        async with get_async_sandbox_client() as client:
            source = await client.get_sandbox(name=sandbox_id)
            if not source.id:
                raise PermissionError("Missing sandbox ID")
            source_id = UUID(str(source.id))
            if source.status == "provisioning":
                source = await client.wait_for_sandbox(str(source_id))
            if str(source.id) != str(source_id):
                raise PermissionError("Unexpected client identity")
            await self.api.request(
                "POST",
                f"/boxes/{filer.id}/links",
                json={"source": str(source_id), "port": 2049},
                timeout=15,
            )
            await self.run(thread_id, source, "client.sh", filer.hostname, str(source_id))

    @staticmethod
    async def run(thread_id: str, box: AsyncSandbox, script: str, *args: str) -> None:
        text = await asyncio.to_thread((_SCRIPTS / script).read_text)
        command = shlex.join(["bash", "-c", text, script, *args])
        chunks: list[str] = []
        started = monotonic()
        result = None
        try:
            result = await box.run(command, timeout=_SCRIPT_TIMEOUT, on_stdout=chunks.append)
            if result.exit_code != 0:
                raise RuntimeError(f"NFS setup {script} failed with exit code {result.exit_code}")
        except Exception as exc:
            elapsed = monotonic() - started
            exit_code = result.exit_code if result else None
            stdout = result.stdout if result else "".join(chunks)
            markers = set(re.findall(r"^\s*echo (robin-nfs:[a-z_]+)$", text, re.MULTILINE))
            step = next(
                (
                    line.removeprefix("robin-nfs:")
                    for line in reversed(stdout.splitlines())
                    if line in markers
                ),
                "unknown",
            )
            if isinstance(exc, (CommandTimeoutError, TimeoutError)) or (
                step == "probe_mount" and exit_code == 124
            ):
                timeout_status = "confirmed"
            elif exit_code == -1:
                timeout_status = "suspected" if elapsed >= _SCRIPT_TIMEOUT else "unknown"
            else:
                timeout_status = "not_reported"
            logger.warning(
                "NFS setup failed",
                extra={
                    "agent_thread_id": thread_id,
                    "sandbox_id": str(box.id),
                    "script": script,
                    "last_step": step,
                    "elapsed_ms": int(elapsed * 1000),
                    "timeout_status": timeout_status,
                    "exit_code": exit_code,
                    "error_type": type(exc).__name__,
                },
            )
            raise
