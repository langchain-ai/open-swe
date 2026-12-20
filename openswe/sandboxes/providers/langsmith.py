"""LangSmith sandbox backend integration."""

import asyncio
import logging
import secrets
import shlex
import weakref
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict
from uuid import uuid7

import httpx2
from deepagents.backends import LangSmithSandbox
from deepagents.backends.protocol import (
    DeleteResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileInfo,
    LsResult,
    ReadResult,
    SandboxBackendProtocol,
    WriteResult,
)
from langsmith.sandbox import (
    AsyncCommandHandle,
    AsyncSandbox,
    AsyncSandboxClient,
    CommandTimeoutError,
    ResourceNotFoundError,
    Sandbox,
    SandboxClient,
    SandboxClientError,
    SandboxConnectionError,
    SandboxOperationError,
    SandboxServerReloadError,
)
from pydantic import BaseModel, JsonValue, TypeAdapter
from runtime_api.catalog import SandboxCreate
from runtime_api.sandbox_proxy import GITHUB_PROXY_RULES
from runtime_api.sandbox_setup import GitIdentity

from openswe.config import ENV
from openswe.sandboxes.cloud_identity import federated_cloud
from openswe.sandboxes.configuration import ExecutionConfiguration, SandboxIdleTTL
from openswe.sandboxes.paths import WORKSPACE_DIR, forget_work_dir, remember_work_dir
from openswe.sandboxes.providers.langsmith_api import SandboxAPI
from openswe.sandboxes.providers.registry import SandboxCommandUnconfirmed, SandboxGoneError
from openswe.sandboxes.ranges import FileTooLargeError
from openswe.sandboxes.retry import retry_transient_sandbox_errors
from openswe.utils.http_pool import pooled_transport
from openswe.utils.startup_trace import asubphase

logger = logging.getLogger(__name__)

try:
    from langsmith.sandbox import SandboxNotReadyError
except ImportError:  # pragma: no cover - depends on langsmith SDK version
    SANDBOX_NOT_READY_ERRORS: tuple[type[BaseException], ...] = ()
else:
    SANDBOX_NOT_READY_ERRORS = (SandboxNotReadyError,)

DEFAULT_SNAPSHOT_FS_CAPACITY_BYTES = 128 * 1024**3
DEFAULT_SANDBOX_VCPUS = 4
DEFAULT_SANDBOX_MEM_BYTES = 16 * 1024**3
# 0: LangSmith keeps a stopped sandbox until Robin deletes it, when its thread is deleted or
# its pull request closes (``ThreadSandbox``).
DEFAULT_SANDBOX_DELETE_AFTER_STOP_SECONDS = 0
SANDBOX_CREATE_MAX_ATTEMPTS = 3
SANDBOX_CREATE_RETRY_DELAYS_SECONDS = (1.0, 3.0)
SANDBOX_CREATE_RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
# How long connecting to a sandbox still booting waits for it: as long as MDA's own first use
# waits, retries included.
SANDBOX_BOOT_TIMEOUT_SECONDS = 90
PROXY_CONFIG_TIMEOUT_SECONDS = 10.0
# The API cannot push a proxy config while the host suspends an idle sandbox, which
# takes up to about three minutes; outlast that rather than fail the run.
PROXY_CONFIG_RETRY_WINDOW_SECONDS = 180.0
PROXY_CONFIG_RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
SERVICE_URL_TIMEOUT_SECONDS = 15.0
# The capture request answers only once the capture lands, and squashing a large overlay
# sandbox's layers can take up to the API's 20-minute capture budget; outlast it.
SNAPSHOT_CAPTURE_REQUEST_TIMEOUT_SECONDS = 1260.0
_KILL_TIMEOUT_SECONDS = 5.0
# A command start normally gets its "started" frame in well under a second, but the odd
# start stalls with no error; re-send it rather than wait out the SDK's 60s read timeout.
_START_TIMEOUT_SECONDS = 10.0
# The most entries the sandbox file API returns for one listing.
_LS_MAX_ENTRIES = 1000
# A file API listing answers in well under a second, but the odd one stalls connecting
# or in the guest for minutes; the listing command answers those instead.
_FILE_API_LS_TIMEOUT_SECONDS = 5.0
# Above this, a file API read would pull the whole file into the worker to return
# one page; the base class's read script pages inside the sandbox instead.
_FILE_API_READ_MAX_BYTES = 2 * 1024 * 1024
_DOWNLOAD_CONCURRENCY = 16


def service_identity_jwks_url() -> str:
    """Where an app in a sandbox verifies the identity token LangSmith forwards to it.

    The keys are served by the API host, not by the app origin the token names as
    its issuer.
    """
    return f"{SandboxAPI.from_env().api_root}/.well-known/jwks.json"


def _parse_optional_int(name: str, default: int) -> int:
    raw = ENV[name].optional()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        msg = f"{name} must be an integer, got {raw!r}"
        raise ValueError(msg) from e


def _execute_client_grace_seconds() -> int:
    """Extra wall-clock seconds the client waits past a command's own timeout
    before giving up and killing it. The server is meant to enforce the command
    timeout; this is the client-side backstop for when it doesn't."""
    return _parse_optional_int("SANDBOX_EXECUTE_CLIENT_GRACE_SECONDS", 30)


def _get_sandbox_snapshot_config() -> tuple[int, int, int, int, int]:
    """Get sandbox snapshot configuration from environment."""
    fs_capacity_bytes = _parse_optional_int(
        "DEFAULT_SANDBOX_SNAPSHOT_FS_CAPACITY_BYTES", DEFAULT_SNAPSHOT_FS_CAPACITY_BYTES
    )
    vcpus = _parse_optional_int("DEFAULT_SANDBOX_VCPUS", DEFAULT_SANDBOX_VCPUS)
    mem_bytes = _parse_optional_int("DEFAULT_SANDBOX_MEM_BYTES", DEFAULT_SANDBOX_MEM_BYTES)
    idle_ttl_seconds = SandboxIdleTTL.seconds()
    delete_after_stop_seconds = _parse_optional_int(
        "DEFAULT_SANDBOX_DELETE_AFTER_STOP_SECONDS",
        DEFAULT_SANDBOX_DELETE_AFTER_STOP_SECONDS,
    )
    return (
        fs_capacity_bytes,
        vcpus,
        mem_bytes,
        idle_ttl_seconds,
        delete_after_stop_seconds,
    )


def get_sandbox_proxy_config(
    create_params: dict[str, Any] | None,
) -> dict[str, Any] | None:
    proxy_config = (create_params or {}).get("proxy_config")
    return dict(proxy_config) if isinstance(proxy_config, dict) else None


_json_object = TypeAdapter(dict[str, JsonValue])


class LangSmithCreateOptions(BaseModel):
    """What a new sandbox is created with, the deployment's defaults filled in."""

    snapshot_id: str | None = None
    fs_capacity_bytes: int
    vcpus: int | None = None
    mem_bytes: int | None = None
    idle_ttl_seconds: int
    delete_after_stop_seconds: int
    # The other ``create_sandbox`` arguments, from ``ExecutionConfiguration.CREATE_PARAMS``.
    # Stored run profiles are digested with this field's name, so it keeps it.
    extra_fields: dict[str, JsonValue] = {}

    @classmethod
    def resolve(
        cls,
        *,
        snapshot_id: str | None = None,
        mem_bytes: int | None = None,
        vcpus: int | None = None,
        fs_capacity_bytes: int | None = None,
        create_params: dict[str, Any] | None = None,
    ) -> LangSmithCreateOptions:
        (
            default_fs_capacity_bytes,
            default_vcpus,
            default_mem_bytes,
            idle_ttl_seconds,
            delete_after_stop_seconds,
        ) = _get_sandbox_snapshot_config()
        if mem_bytes is None and vcpus is None:
            mem_bytes, vcpus = default_mem_bytes, default_vcpus
        extra_fields = dict(create_params or {})
        ExecutionConfiguration.check_create_param_keys(extra_fields)
        # A TTL in ``create_params`` overrides the deployment's default; null keeps it.
        if (idle := extra_fields.pop("idle_ttl_seconds", None)) is not None:
            idle_ttl_seconds = idle
        if (after_stop := extra_fields.pop("delete_after_stop_seconds", None)) is not None:
            delete_after_stop_seconds = after_stop
        return cls(
            snapshot_id=snapshot_id or None,
            fs_capacity_bytes=(
                fs_capacity_bytes if fs_capacity_bytes is not None else default_fs_capacity_bytes
            ),
            vcpus=vcpus,
            mem_bytes=mem_bytes,
            idle_ttl_seconds=idle_ttl_seconds,
            delete_after_stop_seconds=delete_after_stop_seconds,
            extra_fields=_json_object.validate_python(extra_fields),
        )


class GitHubProxyHeader(TypedDict):
    name: str
    type: Literal["opaque", "plaintext"]
    value: str


class GitHubProxyRule(TypedDict):
    name: str
    match_hosts: list[str]
    headers: list[GitHubProxyHeader]
    env_vars: NotRequired[dict[str, str]]


def _github_proxy_rules(github_token: str | None) -> list[GitHubProxyRule]:
    if not github_token:
        return []
    # GitHub enforces repository IDs on the token, including for mixed-case URLs.
    rules: list[GitHubProxyRule] = []
    for rule in GITHUB_PROXY_RULES:
        header: GitHubProxyHeader = {
            "name": "Authorization",
            "type": "opaque",
            "value": rule.authorization(github_token),
        }
        written: GitHubProxyRule = {
            "name": rule.name,
            "match_hosts": list(rule.hosts),
            "headers": [header],
        }
        if rule.env_vars:
            written["env_vars"] = dict(rule.env_vars)
        rules.append(written)
    return rules


def _proxy_config_retry_after(exc: BaseException) -> float | None:
    if not isinstance(exc, httpx2.HTTPStatusError):
        return None
    raw = exc.response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        delay = float(raw)
    except ValueError:
        return None
    return max(delay, 0.0)


def _is_retryable_proxy_config_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx2.HTTPStatusError):
        return exc.response.status_code in PROXY_CONFIG_RETRYABLE_STATUS_CODES
    return isinstance(exc, httpx2.TransportError)


def _is_retryable_sandbox_create_error(exc: BaseException) -> bool:
    # A stalled create may have succeeded server-side; an orphan its idle TTL stops beats failing.
    if isinstance(exc, httpx2.TransportError):
        return True
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code in SANDBOX_CREATE_RETRYABLE_STATUS_CODES
    return exc.__class__.__name__ in {
        "ResourceCreationError",
        "SandboxAPIError",
        "SandboxConnectionError",
        "SandboxNotReadyError",
    }


async def _booted_sandbox(client: AsyncSandboxClient, sandbox_id: str) -> Any:
    """The sandbox once it has booted: MDA asks for a thread's sandbox without waiting for it."""
    sandbox = await client.get_sandbox(name=sandbox_id)
    if sandbox.status != "provisioning":
        return sandbox
    return await client.wait_for_sandbox(
        sandbox_id, timeout=SANDBOX_BOOT_TIMEOUT_SECONDS, poll_interval=0.5
    )


async def _reuse_existing_sandbox(client: AsyncSandboxClient, sandbox_id: str) -> Any:
    try:
        return await _booted_sandbox(client, sandbox_id)
    except ResourceNotFoundError as e:
        msg = f"Failed to connect to existing sandbox '{sandbox_id}': {e}"
        raise SandboxGoneError(msg) from e
    except Exception as e:
        msg = f"Failed to connect to existing sandbox '{sandbox_id}': {e}"
        raise RuntimeError(msg) from e


async def _create_sandbox_with_retry(create: Callable[[], Awaitable[AsyncSandbox]]) -> AsyncSandbox:
    for attempt in range(SANDBOX_CREATE_MAX_ATTEMPTS):
        try:
            return await create()
        except Exception as exc:
            if attempt == SANDBOX_CREATE_MAX_ATTEMPTS - 1 or not _is_retryable_sandbox_create_error(
                exc
            ):
                raise
            delay = SANDBOX_CREATE_RETRY_DELAYS_SECONDS[
                min(attempt, len(SANDBOX_CREATE_RETRY_DELAYS_SECONDS) - 1)
            ]
            logger.warning(
                "Failed to create LangSmith sandbox; retrying",
                extra={"error_type": type(exc).__name__, "attempt": attempt + 1, "delay_s": delay},
            )
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable sandbox retry state")


async def _patch_sandbox(
    client: httpx2.AsyncClient,
    url: str,
    payload: dict[str, Any],
    api: SandboxAPI,
    sandbox_name: str,
) -> None:
    async def patch() -> None:
        response = await client.patch(url, json=payload, headers=api.headers())
        api.raise_for_status(response)

    await retry_transient_sandbox_errors(
        patch,
        description=f"update of sandbox {sandbox_name}",
        max_elapsed=PROXY_CONFIG_RETRY_WINDOW_SECONDS,
        retryable=_is_retryable_proxy_config_error,
        retry_after=_proxy_config_retry_after,
    )


def sandbox_proxy_config(
    github_token: str | None,
    *,
    base_proxy_config: Mapping[str, object] | None = None,
    federated_rules: Sequence[dict[str, JsonValue]] | None = None,
) -> dict[str, JsonValue]:
    """The sandbox's proxy config: GitHub's rules with ``github_token``, none without one, and
    the custom settings of ``base_proxy_config``.

    ``federated_rules`` are the cloud identity rules read from the live sandbox, which replace
    any in ``base_proxy_config``; without them, the base config's are kept."""
    from openswe.sandboxes.tool_access import TOOLS_RULE

    proxy_config = dict(base_proxy_config or {})
    custom_rules = proxy_config.get("rules")
    # Written afresh, or credentials saved by built-in integrations since removed.
    replaced = {
        *(rule.name for rule in GITHUB_PROXY_RULES),
        TOOLS_RULE,
        "github-public",
        "open-swe-langsmith",
        "stagehand-model",
    }
    preserved_rules = [
        rule
        for rule in (custom_rules if isinstance(custom_rules, list) else [])
        if not isinstance(rule, dict) or rule.get("name") not in replaced
    ]
    if federated_rules is not None:
        # Federation is fixed at creation, including its absence on older sandboxes, and
        # LangSmith allows one rule per cloud.
        federated_clouds = {rule.get("type") for rule in federated_rules}
        preserved_rules = [
            *(
                rule
                for rule in preserved_rules
                if not federated_cloud(rule)
                and not (isinstance(rule, dict) and rule.get("type") in federated_clouds)
            ),
            *federated_rules,
        ]
    proxy_config["rules"] = [*_github_proxy_rules(github_token), *preserved_rules]
    return _json_object.validate_python(proxy_config)


class AdoptedSandbox(BaseModel):
    """A live sandbox as adopting it left it: the cloud identity rules it was created with,
    and the environment its commands find, None where adopting could not set it."""

    rules: list[dict[str, JsonValue]]
    env_vars: dict[str, str] | None


class LiveSandboxProxy:
    """The proxy config of live sandbox ``name``, read and written through LangSmith's API.

    LangSmith fixes a sandbox's cloud identity rules when it is created and refuses a write
    that changes them (HTTP 422), so every config written here keeps the ones read from it.
    """

    def __init__(self, api: SandboxAPI, name: str) -> None:
        self.api = api
        self.name = name
        self.url = f"{api.endpoint}/boxes/{name}"

    @classmethod
    async def adopt(cls, name: str, *, env_vars: Mapping[str, str]) -> AdoptedSandbox | None:
        """Live sandbox ``name``'s cloud identity rules, with its own environment set to hold
        ``env_vars``; None without a LangSmith API key, which nothing could read them with.

        A sandbox created before its commands' environment came from its own run config has
        it from its old proxy config's rules, which the config MDA writes no longer carries.
        Reading the rules raises when it fails, while the host suspends an idle sandbox
        included; a failed environment write leaves the commands without it until the next
        adoption sets it.
        """
        api = SandboxAPI.from_env()
        if not api.api_key:
            return None
        live = cls(api, name)
        async with httpx2.AsyncClient(
            transport=pooled_transport(), timeout=PROXY_CONFIG_TIMEOUT_SECONDS
        ) as client:
            sandbox = await live.live(client)
            rules = cls.federated_rules_in(sandbox)
            try:
                await live.set_env(client, sandbox.get("run_config"), env_vars)
            except Exception:
                logger.warning(
                    "Could not set the sandbox's environment",
                    exc_info=True,
                    extra={"sandbox_id": name},
                )
                return AdoptedSandbox(rules=rules, env_vars=None)
            return AdoptedSandbox(rules=rules, env_vars=dict(env_vars))

    async def live(self, client: httpx2.AsyncClient) -> dict[str, JsonValue]:
        """This sandbox as LangSmith answers for it now, retried for as long as the host takes
        to suspend an idle sandbox."""

        async def get() -> dict[str, JsonValue]:
            response = await client.get(self.url, headers=self.api.headers())
            self.api.raise_for_status(response)
            return _json_object.validate_python(response.json())

        return await retry_transient_sandbox_errors(
            get,
            description=f"proxy config of sandbox {self.name}",
            max_elapsed=PROXY_CONFIG_RETRY_WINDOW_SECONDS,
            retryable=_is_retryable_proxy_config_error,
            retry_after=_proxy_config_retry_after,
        )

    @staticmethod
    def federated_rules_in(sandbox: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
        """The cloud identity rules in live sandbox ``sandbox``'s proxy config."""
        current = sandbox.get("proxy_config")
        rules = current.get("rules") if isinstance(current, dict) else None
        return [
            rule
            for rule in (rules if isinstance(rules, list) else [])
            if isinstance(rule, dict) and federated_cloud(rule)
        ]

    async def set_env(
        self, client: httpx2.AsyncClient, run_config: JsonValue, env_vars: Mapping[str, str]
    ) -> None:
        """Have this sandbox's own environment hold ``env_vars``, over its ``run_config``.

        LangSmith replaces a sandbox's whole run config on an update, but merges its
        environment key by key, so the rest of it is kept, and pushes the change to a running
        sandbox."""
        current = run_config if isinstance(run_config, dict) else {}
        held = current.get("env_vars")
        held = held if isinstance(held, dict) else {}
        if all(held.get(name) == value for name, value in env_vars.items()):
            return
        wanted = {**held, **env_vars}
        updated = {**current, "env_vars": wanted}
        await _patch_sandbox(client, self.url, {"run_config": updated}, self.api, self.name)

    async def config(
        self,
        client: httpx2.AsyncClient,
        github_token: str | None,
        *,
        base_proxy_config: Mapping[str, object] | None = None,
    ) -> dict[str, JsonValue]:
        """``sandbox_proxy_config`` for this sandbox, its cloud identity rules read from it."""
        return sandbox_proxy_config(
            github_token,
            base_proxy_config=base_proxy_config,
            federated_rules=self.federated_rules_in(await self.live(client)),
        )

    async def write(self, client: httpx2.AsyncClient, proxy_config: dict[str, JsonValue]) -> None:
        await _patch_sandbox(client, self.url, {"proxy_config": proxy_config}, self.api, self.name)

    @classmethod
    async def reapply(cls, name: str) -> bool:
        """Write running sandbox ``name``'s proxy config back to it as it is, which makes
        LangSmith's proxy drop the answers it keeps from the config's callbacks, so the next
        request asks them again; whether it was written. Not without a LangSmith API key, for
        a sandbox that isn't running (its proxy keeps nothing), or for one without callbacks.

        LangSmith hides a secret header's value when it answers and keeps the stored one when
        a write leaves it hidden, so the config goes back unchanged."""
        api = SandboxAPI.from_env()
        if not api.api_key:
            logger.info("No LangSmith API key to rewrite a sandbox's proxy config with")
            return False
        live = cls(api, name)
        async with httpx2.AsyncClient(
            transport=pooled_transport(), timeout=PROXY_CONFIG_TIMEOUT_SECONDS
        ) as client:
            sandbox = await live.live(client)
            proxy_config = sandbox.get("proxy_config")
            if (
                sandbox.get("status") != "ready"
                or not isinstance(proxy_config, dict)
                or not proxy_config.get("callbacks")
            ):
                logger.info(
                    "Not rewriting a sandbox's proxy config",
                    extra={
                        "sandbox_id": name,
                        "status": sandbox.get("status"),
                        "has_callbacks": isinstance(proxy_config, dict)
                        and bool(proxy_config.get("callbacks")),
                    },
                )
                return False
            await live.write(client, proxy_config)
        return True


async def configure_sandbox_proxy(
    sandbox_name: str,
    github_token: str | None,
    *,
    base_proxy_config: dict[str, Any] | None = None,
) -> None:
    """Inject GitHub credentials while preserving custom proxy settings, on a sandbox no
    thread works in, such as an image build's."""
    api = SandboxAPI.from_env()
    if not api.api_key:
        logger.warning("No LangSmith API key found, skipping sandbox proxy configuration")
        return
    live = LiveSandboxProxy(api, sandbox_name)
    async with httpx2.AsyncClient(
        transport=pooled_transport(), timeout=PROXY_CONFIG_TIMEOUT_SECONDS
    ) as client:
        proxy_config = await live.config(client, github_token, base_proxy_config=base_proxy_config)
        await live.write(client, proxy_config)
    logger.info("Configured sandbox proxy", extra={"sandbox_id": sandbox_name})


class WorkspaceServiceURL(BaseModel):
    """LangSmith's reply to sharing a sandbox port with the workspace."""

    service_url: str
    access: Literal["workspace"]


async def create_workspace_service_url(sandbox_id: str, port: int) -> str:
    """Share ``port`` of a sandbox with the workspace and return its URL.

    The URL carries no token and never expires, so the same link keeps working
    for as long as the sandbox does; its viewers authenticate with their own
    LangSmith session. LangSmith refuses it while an unexpired service token
    exists for the same port.
    """
    response = await SandboxAPI.from_env().request(
        "POST",
        f"/boxes/{sandbox_id}/service-url",
        json={"port": port, "access": "workspace"},
        timeout=SERVICE_URL_TIMEOUT_SECONDS,
    )
    return WorkspaceServiceURL.model_validate(response.json()).service_url


type _ClientKey = tuple[str | None, str, tuple[tuple[str, str], ...]]


class _SandboxClientPool:
    """Shared ``AsyncSandboxClient`` and ``SandboxClient`` instances keyed by credentials.

    Constructing a fresh client per call rebuilds its TLS trust store on the event
    loop and discards pooled connections. Async clients are scoped to the running
    event loop; sync clients are thread-safe and shared across threads.
    """

    def __init__(self) -> None:
        self._async_clients: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[_ClientKey, AsyncSandboxClient]
        ] = weakref.WeakKeyDictionary()
        self._sync_clients: dict[_ClientKey, SandboxClient] = {}

    @staticmethod
    def _key(
        api_key: str | None,
        api_endpoint: str,
        headers: Mapping[str, str],
    ) -> _ClientKey:
        return (api_key, api_endpoint, tuple(sorted(headers.items())))

    def async_client(
        self,
        *,
        api_key: str | None,
        api_endpoint: str,
        headers: Mapping[str, str],
    ) -> AsyncSandboxClient:
        loop = asyncio.get_running_loop()
        clients = self._async_clients.setdefault(loop, {})
        key = self._key(api_key, api_endpoint, headers)
        client = clients.get(key)
        if client is None:
            client = clients[key] = AsyncSandboxClient(
                api_key=api_key,
                api_endpoint=api_endpoint,
                headers=headers,
            )
        return client

    def default_async_client(self) -> AsyncSandboxClient:
        """Shared ``AsyncSandboxClient`` for the resolved sandbox LangSmith credentials."""
        api = SandboxAPI.from_env()
        return self.async_client(
            api_key=api.api_key,
            api_endpoint=api.endpoint,
            headers=api.workspace_headers,
        )

    def sync_client(
        self,
        *,
        api_key: str | None,
        api_endpoint: str,
        headers: Mapping[str, str],
    ) -> SandboxClient:
        key = self._key(api_key, api_endpoint, headers)
        client = self._sync_clients.get(key)
        if client is None:
            client = self._sync_clients[key] = SandboxClient(
                api_key=api_key,
                api_endpoint=api_endpoint,
                headers=headers,
            )
        return client

    async def close(self) -> None:
        """Close the running loop's async clients and all sync clients."""
        loop = asyncio.get_running_loop()
        for async_client in self._async_clients.pop(loop, {}).values():
            await async_client.aclose()
        sync_clients = list(self._sync_clients.values())
        self._sync_clients.clear()
        for sync_client in sync_clients:
            sync_client.close()


SANDBOX_CLIENTS = _SandboxClientPool()


def get_async_sandbox_client() -> AsyncSandboxClient:
    """Build an unshared ``AsyncSandboxClient`` owned by the caller.

    Prefer ``SANDBOX_CLIENTS.default_async_client()`` for normal operations; use this
    only when the caller must mutate or close the client independently (such as
    ``capture_snapshot_with_tag``).
    """
    api = SandboxAPI.from_env()
    return AsyncSandboxClient(
        api_key=api.api_key, api_endpoint=api.endpoint, headers=api.workspace_headers
    )


async def capture_snapshot_with_tag(
    client: AsyncSandboxClient,
    sandbox_id: str,
    name: str,
    tag: str,
    *,
    timeout: int,
) -> Any:
    """Capture ``sandbox_id`` as ``name:tag``.

    Snapshots are Docker-style: ``name:tag`` is a mutable pointer at immutable
    content, so re-capturing a tag moves it rather than colliding. The Python SDK
    has no ``tag`` parameter yet, so the field is injected into the capture body
    along with a request timeout longer than the client's default, which
    ``timeout`` does not cover: it only bounds the wait for the snapshot to be ready.
    """
    # Reaching into the SDK's transport is the whole mechanism: there is no public
    # seam for a field the client does not model.
    original_post = client._http.post  # noqa: SLF001

    async def post_with_tag(url: Any, *args: Any, **kwargs: Any) -> Any:
        payload = kwargs.get("json")
        if str(url).endswith("/snapshot") and isinstance(payload, dict):
            kwargs["json"] = {**payload, "tag": tag}
            kwargs["timeout"] = SNAPSHOT_CAPTURE_REQUEST_TIMEOUT_SECONDS
        return await original_post(url, *args, **kwargs)

    client._http.post = post_with_tag  # noqa: SLF001 # ty: ignore[invalid-assignment]
    try:
        return await client.capture_snapshot(sandbox_id, name, timeout=timeout)
    finally:
        client._http.post = original_post  # noqa: SLF001 # ty: ignore[invalid-assignment]


async def sandbox_exists(sandbox_id: str) -> bool:
    """Whether LangSmith still has the sandbox; raises when it cannot tell."""
    client = SANDBOX_CLIENTS.default_async_client()
    try:
        await client.get_sandbox(name=sandbox_id)
    except ResourceNotFoundError:
        return False
    return True


async def connect_async_langsmith_sandbox(sandbox_id: str) -> AsyncSandbox:
    client = SANDBOX_CLIENTS.default_async_client()
    return await _booted_sandbox(client, sandbox_id)


async def create_langsmith_sandbox(
    sandbox_id: str | None = None,
    *,
    snapshot_id: str | None = None,
    mem_bytes: int | None = None,
    vcpus: int | None = None,
    fs_capacity_bytes: int | None = None,
    create_params: dict[str, Any] | None = None,
    prepare_work_dir: bool = True,
) -> SandboxBackendProtocol:
    """Create or connect to a LangSmith sandbox without automatic cleanup.

    This function directly uses the LangSmithProvider to create/connect to sandboxes
    without the context manager cleanup, allowing sandboxes to persist across
    multiple agent invocations.

    Args:
        sandbox_id: Optional existing sandbox ID to connect to.
                   If None, creates a new sandbox.
        snapshot_id: Optional repo-scoped snapshot to boot from. When omitted,
            uses the API's root snapshot.
        mem_bytes: Optional memory capacity override for a newly-created sandbox.
        vcpus: Optional virtual CPU count override for a newly-created sandbox.
        fs_capacity_bytes: Optional filesystem capacity override for a newly-created sandbox.
        create_params: Optional additional fields merged into the sandbox create body,
            such as a ``proxy_config`` whose cloud identity rules are fixed at creation.
        prepare_work_dir: Whether a new sandbox creates ``/workspace`` before returning.

    Returns:
        SandboxBackendProtocol instance
    """
    options = LangSmithCreateOptions.resolve(
        snapshot_id=snapshot_id,
        mem_bytes=mem_bytes,
        vcpus=vcpus,
        fs_capacity_bytes=fs_capacity_bytes,
        create_params=create_params,
    )
    provider = LangSmithProvider(api_key=SandboxAPI.from_env().api_key)
    backend = await provider.get_or_create(
        sandbox_id=sandbox_id,
        snapshot_id=options.snapshot_id or "",
        fs_capacity_bytes=options.fs_capacity_bytes,
        vcpus=options.vcpus,
        mem_bytes=options.mem_bytes,
        idle_ttl_seconds=options.idle_ttl_seconds,
        delete_after_stop_seconds=options.delete_after_stop_seconds,
        create_params=create_params,
    )

    if sandbox_id is None and prepare_work_dir:
        await backend.aexecute(f"mkdir -p {WORKSPACE_DIR}")
    return backend


def _log_abandoned_result(task: asyncio.Future[Any]) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.debug("Killed sandbox command ended with an error", exc_info=exc)


class TimeoutLangSmithSandbox(LangSmithSandbox):
    """LangSmith backend that enforces a client-side execution deadline.

    The langsmith SDK's default execute path is now a WebSocket stream with no
    client-side read deadline: on a live socket where the dataplane never emits
    an exit/error frame, ``CommandHandle.result`` blocks forever and wedges the
    run (the blocking call sits in a thread that cancellation can't reclaim).

    We drive a non-blocking ``CommandHandle`` ourselves and, if the command
    overruns its own timeout by the grace window, kill it and surface a
    timed-out tool result instead of hanging the graph. WebSocket connect
    failures fall back to the base wait=True path, whose HTTP fallback carries
    its own request deadline.
    """

    _git_identity_pending: str | None = None
    _git_identity: GitIdentity = GitIdentity()
    _git_identity_lock: asyncio.Lock | None = None
    _shared_async_sandbox: AsyncSandbox | None = None

    def __init__(
        self,
        sandbox: Sandbox,
        *,
        async_sandbox: AsyncSandbox | None = None,
    ) -> None:
        super().__init__(sandbox)
        self._shared_async_sandbox = async_sandbox

    def _aget_sandbox(self) -> AsyncSandbox:
        # TODO: Pass `async_sandbox` directly to `LangSmithSandbox.__init__` once
        # `langchain-ai/deepagents` accepts a borrowed async sandbox/client.
        if self._shared_async_sandbox is not None:
            return self._shared_async_sandbox
        return super()._aget_sandbox()

    async def aclose(self) -> None:
        # Drop the borrowed reference without closing the process-wide pool; still
        # close any private client the base class created on fallback.
        self._shared_async_sandbox = None
        await super().aclose()

    @property
    def sandbox(self) -> Any:
        return self._sandbox

    def reset_git_identity(self, identity: GitIdentity) -> None:
        """Apply ``identity`` before the next command, without another connection."""
        self._git_identity = identity
        self._git_identity_pending = f"__open_swe_git_identity_{secrets.token_hex(16)}__\n"
        forget_work_dir(self)

    async def ensure_git_identity(self) -> None:
        """Attempt a pending reset without making a failed identity write fail preparation."""
        if self._git_identity_pending is not None:
            try:
                result = await self.aexecute(":", timeout=30)
                if result.exit_code != 0:
                    logger.warning(
                        "Failed to write the bot Git identity",
                        extra={"sandbox_id": self.id, "log_tail": result.output[-2000:]},
                    )
            except Exception:
                logger.warning(
                    "Failed to write the bot Git identity",
                    extra={"sandbox_id": self.id},
                    exc_info=True,
                )

    def get_work_dir(self) -> str:
        """Repositories live in ``/workspace/<repo>``, where workspace images preload them."""
        return WORKSPACE_DIR

    _WS_FALLBACK_ERRORS = (
        SandboxConnectionError,
        SandboxServerReloadError,
        ImportError,
        OSError,
        TypeError,
    )

    def _deadline(self, effective_timeout: int) -> int:
        return effective_timeout + _execute_client_grace_seconds()

    @staticmethod
    def _result_to_response(result: Any) -> ExecuteResponse:
        output = result.stdout or ""
        if result.stderr:
            output += "\n" + result.stderr if output else result.stderr
        return ExecuteResponse(output=output, exit_code=result.exit_code, truncated=False)

    @staticmethod
    def _timeout_response(seconds: int, *, server_side: bool) -> ExecuteResponse:
        where = "on the sandbox" if server_side else "by the client and killed"
        return ExecuteResponse(
            output=f"Command timed out after {seconds}s {where}.",
            exit_code=124,
            truncated=False,
        )

    @staticmethod
    async def _asafe_kill(handle: Any) -> None:
        try:
            await handle.kill()
        except Exception:  # noqa: BLE001 - best-effort cleanup of a wedged command
            logger.warning("Failed to kill timed-out sandbox command", exc_info=True)

    async def _akill_and_drain(self, handle: Any, result_task: asyncio.Future[Any]) -> None:
        """Kill the command, then release its stream, each within a bounded wait."""
        kill = asyncio.ensure_future(self._asafe_kill(handle))
        await asyncio.wait({kill}, timeout=_KILL_TIMEOUT_SECONDS)
        kill.cancel()
        result_task.add_done_callback(_log_abandoned_result)
        result_task.cancel()
        await asyncio.wait({result_task}, timeout=_KILL_TIMEOUT_SECONDS)

    async def _abase_execute(self, command: str, timeout: int | None) -> ExecuteResponse:
        return await LangSmithSandbox.aexecute(self, command, timeout=timeout)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        raise NotImplementedError("TimeoutLangSmithSandbox is async-only; use aexecute.")

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Read small files through the sandbox file API rather than a read script.

        Every command opens its own exec WebSocket, while the file API reuses the
        client's pooled HTTP connection. The file API returns the whole file, so
        large files, and files the API cannot stat, go through the read script,
        which pages inside the sandbox.
        """
        try:
            stat = await self._aget_sandbox().stat(file_path)
        except SandboxClientError:
            logger.debug("Sandbox file API stat failed; using the read script", exc_info=True)
            return await super().aread(file_path, offset, limit)
        if stat.size_bytes > _FILE_API_READ_MAX_BYTES:
            return await super().aread(file_path, offset, limit)
        return await asyncio.to_thread(self.read, file_path, offset, limit)

    async def als(self, path: str) -> LsResult:
        """List through the sandbox file API, keeping the listing command for its edge cases.

        The file API caps a listing and answers a file path with no entries, so a
        capped, empty, failed or stalled listing is redone by the base class's command.
        """
        try:
            async with asyncio.timeout(_FILE_API_LS_TIMEOUT_SECONDS):
                listing = await self._aget_sandbox().ls(path, limit=_LS_MAX_ENTRIES)
        except ResourceNotFoundError:
            return LsResult(error=f"Path '{path}': path_not_found")
        except TimeoutError:
            logger.warning(
                "Sandbox file API listing stalled; using the listing command",
                extra={"timeout_seconds": _FILE_API_LS_TIMEOUT_SECONDS},
            )
            return await super().als(path)
        except SandboxClientError:
            logger.debug(
                "Sandbox file API listing failed; using the listing command", exc_info=True
            )
            return await super().als(path)
        if listing.truncated or not listing.matches:
            return await super().als(path)
        return LsResult(entries=[FileInfo(path=m.path, is_dir=m.is_dir) for m in listing.matches])

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Read every file at once, where the base class reads them one request at a time.

        A reviewer reads every trusted ``SKILL.md`` before its first model call,
        dozens on a skill-heavy repo.
        """
        sandbox = self._aget_sandbox()
        limit = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)

        async def download(path: str) -> FileDownloadResponse:
            if not path.startswith("/"):
                return FileDownloadResponse(path=path, content=None, error="invalid_path")
            try:
                async with limit:
                    content = await sandbox.read(path)
            except ResourceNotFoundError:
                return FileDownloadResponse(path=path, content=None, error="file_not_found")
            except SandboxClientError as exc:
                error = "is_directory" if "is a directory" in str(exc).lower() else "file_not_found"
                return FileDownloadResponse(path=path, content=None, error=error)
            return FileDownloadResponse(path=path, content=content, error=None)

        return list(await asyncio.gather(*(download(path) for path in paths)))

    async def aread_range(self, path: str, start: int, end: int, *, limit: int) -> bytes:
        try:
            chunk = await self._aget_sandbox().read_range(path, start=start, end=end)
        except ResourceNotFoundError as exc:
            raise FileNotFoundError(path) from exc
        if max(chunk.total_bytes or 0, len(chunk.content)) > limit:
            raise FileTooLargeError(path)
        # A server that ignores the range sends the whole file; keep only what was asked.
        offset = start - chunk.start
        return chunk.content[offset : offset + end - start + 1]

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Upload through the sandbox file API, which creates missing parent directories.

        The base class first runs a ``mkdir -p`` preflight as its own command.
        """
        try:
            await self._aget_sandbox().write(file_path, content.encode("utf-8"))
        except SandboxClientError as e:
            return WriteResult(error=f"Failed to write file '{file_path}': {e}")
        return WriteResult(path=file_path)

    async def adelete(self, file_path: str) -> DeleteResult:
        quoted = shlex.quote(file_path)
        exists = await self.aexecute(f"test -e {quoted} || test -L {quoted}")
        if exists.exit_code is not None and exists.exit_code != 0:
            return DeleteResult(error=f"Error: '{file_path}' not found")
        result = await self.aexecute(f"rm -rf {quoted}")
        if result.exit_code == 0:
            return DeleteResult(path=file_path)
        return DeleteResult(
            error=f"Error deleting file '{file_path}': {result.output.strip() or 'unknown error'}"
        )

    async def aexecute(
        self,
        command: str,
        *,
        timeout: int | None = None,  # noqa: ASYNC109 - forwarded semantic timeout, not an asyncio contract
    ) -> ExecuteResponse:
        if self._git_identity_pending is None:
            return await self._aretried_execute(command, timeout)
        if self._git_identity_lock is None:
            self._git_identity_lock = asyncio.Lock()
        async with self._git_identity_lock:
            marker = self._git_identity_pending
            if marker is None:
                return await self._aretried_execute(command, timeout)
            work_dir_ready = f"{marker}work-dir\n"
            identity_ready = f"{marker}identity\n"
            command_started = f"{marker}command\n"
            prepared = (
                f"{{ if mkdir -p {shlex.quote(WORKSPACE_DIR)} && test -w {shlex.quote(WORKSPACE_DIR)}; "
                f"then printf %s {shlex.quote(work_dir_ready)}; fi; }} 2>&1; "
                f"{{ if git config --global user.name {shlex.quote(self._git_identity.name)} && "
                f"git config --global user.email {shlex.quote(self._git_identity.email)}; "
                f"then printf %s {shlex.quote(identity_ready)}; fi; }} 2>&1; "
                f"printf %s {shlex.quote(command_started)}; "
                f"exec /bin/bash -c {shlex.quote(command)}"
            )
            try:
                result = await self._aretried_execute(prepared, timeout)
            finally:
                if self._git_identity_pending == marker:
                    self._git_identity_pending = None
            setup, started, output = result.output.partition(command_started)
            if not started:
                return result
            if work_dir_ready in setup:
                remember_work_dir(self, WORKSPACE_DIR)
            else:
                logger.warning(
                    "Could not ready the sandbox work directory", extra={"sandbox_id": self.id}
                )
            if identity_ready not in setup:
                logger.warning(
                    "Failed to write the bot Git identity",
                    extra={"sandbox_id": self.id, "log_tail": setup[-2000:]},
                )
            return ExecuteResponse(
                output=output,
                exit_code=result.exit_code,
                truncated=result.truncated,
            )

    async def _aretried_execute(self, command: str, timeout: int | None) -> ExecuteResponse:
        return await retry_transient_sandbox_errors(
            lambda: self._aexecute_once(command, timeout=timeout),
            description="Sandbox command",
        )

    async def _aexecute_once(
        self,
        command: str,
        *,
        timeout: int | None = None,  # noqa: ASYNC109 - forwarded semantic timeout, not an asyncio contract
    ) -> ExecuteResponse:
        effective = timeout if timeout is not None else self._default_timeout
        if not effective:
            return await super().aexecute(command, timeout=timeout)
        # run(wait=False) opens the WS and reads the "started" frame, so
        # connect/setup failures raise here — fall back to the base path.
        try:
            async with asubphase("sandbox.exec.connect", sandbox_id=self.id):
                handle = await self._astart(command, effective)
        except (*self._WS_FALLBACK_ERRORS, *SANDBOX_NOT_READY_ERRORS, TimeoutError) as exc:
            return await self._afallback_execute(command, timeout, exc)
        deadline = self._deadline(effective)
        # The kill frame travels over the command's own stream, so the kill has
        # to go out before that stream is torn down: waiting on a separate task
        # keeps it open through a timeout or a cancelled run.
        result_task = asyncio.ensure_future(handle.result)
        try:
            async with asubphase("sandbox.exec.result", sandbox_id=self.id):
                await asyncio.wait({result_task}, timeout=deadline)
        except asyncio.CancelledError:
            await self._akill_and_drain(handle, result_task)
            raise
        if not result_task.done():
            await self._akill_and_drain(handle, result_task)
            return self._timeout_response(deadline, server_side=False)
        try:
            result = result_task.result()
        except CommandTimeoutError:
            return self._timeout_response(effective, server_side=True)
        except SandboxOperationError as exc:
            if exc.error_type != "CommandNotFound" or exc.operation != "reconnect":
                raise
            logger.exception(
                "Sandbox lost command state while collecting its result",
                extra={"sandbox_id": self.id, "sandbox_error_type": exc.error_type},
            )
            msg = (
                f"Sandbox {self.id} lost command state while collecting the result: {exc}. "
                "The command may already have run; its outcome is unknown. "
                "This is not a missing shell executable. No automatic retry was attempted. "
                "Check the command's effects before deciding whether to run it again."
            )
            raise SandboxCommandUnconfirmed(msg) from exc
        except (*self._WS_FALLBACK_ERRORS, *SANDBOX_NOT_READY_ERRORS) as exc:
            return await self._afallback_execute(command, timeout, exc)
        return self._result_to_response(result)

    async def _astart(self, command: str, timeout: int) -> AsyncCommandHandle:  # noqa: ASYNC109 - forwarded semantic timeout, not an asyncio contract
        """Start ``command``, re-sending a stalled start once under the same command id."""
        command_id = uuid7().hex
        try:
            return await self._astart_once(command, timeout, command_id)
        except TimeoutError:
            logger.warning(
                "Sandbox command start stalled; re-sending it", extra={"sandbox_id": self.id}
            )
        try:
            return await self._astart_once(command, timeout, command_id)
        except (*self._WS_FALLBACK_ERRORS, *SANDBOX_NOT_READY_ERRORS, TimeoutError) as exc:
            msg = (
                f"Sandbox {self.id} did not confirm command {command_id} after a stalled start. "
                "The command may already have run; its outcome is unknown. "
                "Check its effects before running it again."
            )
            raise SandboxCommandUnconfirmed(msg) from exc

    async def _astart_once(
        self,
        command: str,
        timeout: int,  # noqa: ASYNC109 - forwarded semantic timeout, not an asyncio contract
        command_id: str,
    ) -> AsyncCommandHandle:
        async with asyncio.timeout(_START_TIMEOUT_SECONDS):
            return await self._aget_sandbox().run(
                command, timeout=timeout, wait=False, command_id=command_id
            )

    async def _afallback_execute(
        self, command: str, timeout: int | None, cause: BaseException
    ) -> ExecuteResponse:
        async with asubphase(
            "sandbox.exec.http_fallback", sandbox_id=self.id, reason=type(cause).__name__
        ):
            return await self._abase_execute(command, timeout)


class SandboxProvider(ABC):
    """Interface for creating sandbox backends.

    Intentionally has no delete. A sandbox holds the agent's only copy of its
    working tree, and the thread metadata read fails open to "no sandbox", so a
    delete keyed off it can destroy a live sandbox. Reclamation is the platform's
    job, via the idle TTL and delete-after-stop set at create time.
    """

    @abstractmethod
    async def get_or_create(
        self,
        *,
        sandbox_id: str | None = None,
        **kwargs: Any,
    ) -> SandboxBackendProtocol:
        """Get an existing sandbox, or create one if needed."""
        raise NotImplementedError


class LangSmithProvider(SandboxProvider):
    """LangSmith sandbox provider implementation."""

    def __init__(self, api_key: str | None = None) -> None:
        api = SandboxAPI.from_env()
        self._api_key = api_key or api.api_key
        self._api_endpoint = api.endpoint
        self._headers = api.workspace_headers
        if not self._api_key:
            raise ValueError(SandboxAPI.MISSING_KEY)

    @classmethod
    def validate_startup_config(cls) -> None:
        """Validate env-var configuration at server startup. Raises ValueError if invalid."""
        for name in (
            "DEFAULT_SANDBOX_SNAPSHOT_FS_CAPACITY_BYTES",
            "DEFAULT_SANDBOX_VCPUS",
            "DEFAULT_SANDBOX_MEM_BYTES",
            "DEFAULT_SANDBOX_IDLE_TTL_SECONDS",
            "DEFAULT_SANDBOX_DELETE_AFTER_STOP_SECONDS",
        ):
            raw = ENV[name].optional()
            if raw is None:
                continue
            try:
                value = int(raw)
            except ValueError as e:
                msg = f"{name} must be an integer, got {raw!r}"
                raise ValueError(msg) from e
            if (
                name
                in {
                    "DEFAULT_SANDBOX_IDLE_TTL_SECONDS",
                    "DEFAULT_SANDBOX_DELETE_AFTER_STOP_SECONDS",
                }
                and value < 0
            ):
                msg = f"{name} must be >= 0, got {value}"
                raise ValueError(msg)

    def _wrap(self, sandbox: AsyncSandbox) -> TimeoutLangSmithSandbox:
        sync_client = SANDBOX_CLIENTS.sync_client(
            api_key=self._api_key,
            api_endpoint=self._api_endpoint,
            headers=self._headers,
        )
        return TimeoutLangSmithSandbox(
            sandbox.to_sync(client=sync_client),
            async_sandbox=sandbox,
        )

    async def get_or_create(
        self,
        *,
        sandbox_id: str | None = None,
        timeout: int = 180,
        snapshot_id: str | None = None,
        fs_capacity_bytes: int | None = None,
        vcpus: int | None = None,
        mem_bytes: int | None = None,
        idle_ttl_seconds: int | None = None,
        delete_after_stop_seconds: int | None = None,
        create_params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SandboxBackendProtocol:
        """Get existing or create new LangSmith sandbox.

        Provisioning runs natively async via the shared ``AsyncSandboxClient``. The
        resulting ``AsyncSandbox`` is converted to a sync ``Sandbox`` backed by the
        shared ``SandboxClient`` so it satisfies the deepagents sync
        ``SandboxBackendProtocol`` that ``TimeoutLangSmithSandbox`` and the agent's
        file/execute tools expect.
        """
        if kwargs:
            msg = f"Received unsupported arguments: {list(kwargs.keys())}"
            raise TypeError(msg)
        client = SANDBOX_CLIENTS.async_client(
            api_key=self._api_key,
            api_endpoint=self._api_endpoint,
            headers=self._headers,
        )
        if sandbox_id:
            sandbox = await _reuse_existing_sandbox(client, sandbox_id)
            return self._wrap(sandbox)

        params = dict(create_params or {})
        ExecutionConfiguration.check_create_param_keys(params)
        if "mount_config" in params:
            params["mount_config"] = SandboxCreate.mount_config_argument(params["mount_config"])
        # A TTL in ``create_params`` overrides the one given; null keeps it.
        if (idle := params.pop("idle_ttl_seconds", None)) is not None:
            idle_ttl_seconds = idle
        if (after_stop := params.pop("delete_after_stop_seconds", None)) is not None:
            delete_after_stop_seconds = after_stop
        try:
            sandbox = await _create_sandbox_with_retry(
                lambda: client.create_sandbox(
                    snapshot_id=snapshot_id or "",
                    fs_capacity_bytes=fs_capacity_bytes,
                    vcpus=vcpus,
                    mem_bytes=mem_bytes,
                    idle_ttl_seconds=idle_ttl_seconds,
                    delete_after_stop_seconds=delete_after_stop_seconds,
                    timeout=timeout,
                    **params,
                )
            )
        except Exception as e:
            msg = f"Failed to create sandbox from snapshot '{snapshot_id}': {e}"
            raise RuntimeError(msg) from e

        return self._wrap(sandbox)
