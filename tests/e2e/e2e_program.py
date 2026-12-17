"""What the E2E changes in the Managed Deep Agents agent, wherever it runs.

The agent is the real ``mda/`` project. Two things differ: the model it builds is the
scripted fake (``fake_llm.py``), and the sandboxes it opens are the E2E's stand-ins
for LangSmith's sandbox service (``sandbox_service.py``) on this machine, under
``langgraph dev`` (``mda_entrypoint.py``), or with ``E2E_REAL_SANDBOX=1`` LangSmith's own,
as a sandbox deployment's program always has.

The program has no ``openswe``: the backend's hooks and tools are the harness's own,
reached over HTTP like a deployed runtime does. :func:`apply` runs before the agent
is built, so every model and sandbox it makes is the E2E's.
"""

import hashlib
import logging
import os
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from urllib.parse import urlsplit, urlunsplit

import httpx2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import e2e_env  # noqa: E402, F401  - the E2E's environment, before anything reads it
import sandbox_service  # noqa: E402

logger = logging.getLogger(__name__)


class BackendRelay(BaseHTTPRequestHandler):
    """The harness, as the backend, on this sandbox's loopback.

    MDA calls the backend's endpoints (``identity.py``'s ``resolve_user``) only over
    https or plain http to loopback. In a sandbox deployment the harness is plain
    http at its guest name, so ``OPEN_SWE_BACKEND_URL`` is a loopback address this
    relays to the harness (``E2E_BACKEND_RELAY_TO``). It relays each request, naming
    the harness as its Host: the sandbox's egress proxy sends plain http where the
    Host header says, so a request still naming the loopback address would reach
    whatever listens there on the proxy's side.
    """

    ENV = "E2E_BACKEND_RELAY_TO"
    protocol_version = "HTTP/1.1"
    # Hop-by-hop headers, and those httpx2 sets from the body it sends or decoded.
    _NOT_RELAYED: ClassVar[frozenset[str]] = frozenset(
        {
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "te",
            "trailer",
            "transfer-encoding",
            "upgrade",
            "host",
            "content-length",
            "content-encoding",
        }
    )
    _upstream: ClassVar[str] = ""
    _client: ClassVar[httpx2.Client | None] = None

    @classmethod
    def start_from_env(cls) -> None:
        to = os.environ.get(cls.ENV)
        if not to or cls._client is not None:
            return
        backend = urlsplit(os.environ["OPEN_SWE_BACKEND_URL"])
        if not backend.hostname or not backend.port or not urlsplit(to).hostname:
            raise ValueError(f"OPEN_SWE_BACKEND_URL and {cls.ENV} must name a host and port")
        cls._upstream = to.rstrip("/")
        cls._client = httpx2.Client(transport=httpx2.HTTPTransport(), timeout=300.0)
        server = ThreadingHTTPServer((backend.hostname, backend.port), cls)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def _relay(self) -> None:
        if self._client is None:
            raise RuntimeError("the backend relay has no client")
        length = int(self.headers.get("Content-Length") or 0)
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in self._NOT_RELAYED
        }
        try:
            response = self._client.request(
                self.command,
                self._upstream + self.path,
                content=self.rfile.read(length) if length else None,
                headers=headers,
            )
        except httpx2.HTTPError:
            logger.warning("e2e backend relay: can't reach the harness", exc_info=True)
            self.send_error(502)
            return
        self.send_response(response.status_code)
        for key, value in response.headers.multi_items():
            if key.lower() not in self._NOT_RELAYED:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(response.content)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response.content)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _relay

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        logger.debug("e2e backend relay: " + format, *args)


def _stand_in_sandboxes() -> None:
    from managed_deepagents import _sandbox_blobs as mda_sandbox_blobs
    from managed_deepagents import _sandbox_proxy as mda_sandbox_proxy
    from managed_deepagents import runtime as mda_runtime
    from managed_deepagents._sandbox_binding import read_bound_sandboxes, record_bound_sandbox
    from managed_deepagents.sandbox import SandboxDefinition

    def _stand_in_claim(
        sandbox: SandboxDefinition,
        *,
        scope_key: str,
        config: object = None,
        selection: object = None,
        **_kwargs: object,
    ) -> mda_runtime._SandboxClaim:
        # A stand-in sandbox is ready at once; its first use opens it under the same name.
        # The thread's binding is read as MDA reads it, so the stand-in records itself there.
        name = sandbox_service.mda_sandbox_name(scope_key, sandbox.options.get("existing_sandbox"))
        thread = mda_runtime._sandbox_binding_thread(config, selection)
        bound = read_bound_sandboxes(thread, deployed=False) if thread else None
        binding = (thread, bound) if thread and bound is not None else None
        return mda_runtime._SandboxClaim(None, None, adopted=False, host_name=name, binding=binding)

    def _stand_in_mda_sandbox(
        sandbox: SandboxDefinition,
        *,
        scope_key: str,
        claim: mda_runtime._SandboxClaim | None = None,
        **kwargs: object,
    ) -> tuple[object, str, bool]:
        if claim is None:
            claim = _stand_in_claim(sandbox, scope_key=scope_key, **kwargs)
        name = sandbox_service.mda_sandbox_name(scope_key, sandbox.options.get("existing_sandbox"))
        backend = sandbox_service.open_mda_sandbox(name)
        # Bound as MDA binds a LangSmith sandbox once it boots, so what the run writes to
        # it (offloaded images) is found again from the thread.
        if claim.binding is not None:
            thread, bound = claim.binding
            record_bound_sandbox(thread, name, backend.id, bound)
        # Not a lead's sandbox a subagent opened from the lead's binding.
        return backend, name, False

    def _stand_in_blobs(
        name: str, _sandbox_id: str | None, digests: list[str], prefix: str, _definition: object
    ) -> dict[str, bytes]:
        # The blob route reads a thread's images from its bound sandboxes, which LangSmith
        # would open by name; here they are stand-ins, checked the same way.
        responses = sandbox_service.open_mda_sandbox(name).download_files(
            [f"{prefix}/{digest}" for digest in digests]
        )
        return {
            digest: response.content
            for digest, response in zip(digests, responses, strict=True)
            if response.content is not None
            and hashlib.sha256(response.content).hexdigest() == digest
        }

    def _no_proxy(*_args: object, **_kwargs: object) -> None:
        # LangSmith holds a sandbox's proxy config; the stand-in has none to write.
        return None

    mda_runtime._claim_langsmith_sandbox = _stand_in_claim
    mda_runtime._create_langsmith_sandbox = _stand_in_mda_sandbox
    mda_sandbox_proxy.patch_sandbox_proxy_config = _no_proxy
    mda_sandbox_blobs._read_sandbox = _stand_in_blobs


def _fake_model() -> None:
    # Every model the runtime builds, the run's own and each call's override from the
    # backend, is built here.
    from e2e_env import BASE_URL
    from fake_llm import LAST_SYSTEM_PROMPT, FakeScriptedChatModel, build_script
    from langchain_core.language_models import BaseChatModel
    from rt import models

    LAST_SYSTEM_PROMPT.report_to = f"{BASE_URL}/control/last-system-prompt"

    def _build(_model_id: str, _kwargs_json: str) -> BaseChatModel:
        return FakeScriptedChatModel(script=build_script())

    models._build = _build


def _exit_when_orphaned() -> None:
    # Playwright closes the webServer stdin pipe when its runner exits, as harness.py relies on.
    def watch() -> None:
        try:
            sys.stdin.buffer.read()
        except Exception:
            return
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def _real_sandbox_key() -> None:
    # e2e_env's placeholder LANGSMITH_API_KEY would shadow the deployment's own key, which
    # MDA creates the thread's sandboxes with and a sandbox deployment sets as
    # LANGCHAIN_API_KEY.
    if key := os.environ.get("LANGCHAIN_API_KEY"):
        os.environ["LANGSMITH_API_KEY"] = key


def _dataplane_at_guest_name() -> None:
    """The stack's API names each sandbox's dataplane at the API's address on the runner,
    which a program in a sandbox can't reach; it reaches the same API at its guest name,
    ``E2E_SANDBOX_API_GUEST_URL``. (``mda deploy`` sets ``MDA_SANDBOX_API_ENDPOINT`` itself.)"""
    from langsmith.sandbox import _async_sandbox, _sandbox

    guest = urlsplit(os.environ["E2E_SANDBOX_API_GUEST_URL"])
    for cls in (_sandbox.Sandbox, _async_sandbox.AsyncSandbox):
        original = cls._require_dataplane_url  # noqa: SLF001

        def at_guest_name(self: object, _original: Callable[[Any], str] = original) -> str:
            url = urlsplit(_original(self))
            return urlunsplit(url._replace(scheme=guest.scheme, netloc=guest.netloc))

        cls._require_dataplane_url = at_guest_name  # noqa: SLF001


def apply() -> None:
    BackendRelay.start_from_env()
    if sandbox_service.REAL:
        _real_sandbox_key()
        _dataplane_at_guest_name()
    else:
        _stand_in_sandboxes()
    if not os.environ.get("E2E_REAL_LLM"):
        _fake_model()
    if os.environ.get("E2E_EXIT_WHEN_ORPHANED"):
        _exit_when_orphaned()
