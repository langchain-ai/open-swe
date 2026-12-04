"""LangGraph graph entrypoint for the E2E Managed Deep Agents server.

Serves the graph ``mda build`` compiled from the real ``mda/`` project, with the
model it builds swapped for the scripted fake and LangSmith's sandbox service for
the E2E's stand-in (``sandbox_service.py``), in which MDA creates each thread's sandbox
as it does in LangSmith. It runs in the ``mda/`` project's environment, which has
no ``openswe``: the backend's hooks and tools are the E2E harness's own, reached
over HTTP like a deployed runtime does.
"""

import hashlib
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import e2e_env  # noqa: E402, F401  - the E2E's environment, before anything reads it
import sandbox_service  # noqa: E402

if not sandbox_service.REAL:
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
    ) -> tuple[sandbox_service.StandInSandbox, str, bool]:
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

if not os.environ.get("E2E_REAL_LLM"):
    # From the build directory langgraph dev serves. Every model the runtime builds,
    # the run's own and each call's override from the backend, is built here.
    from e2e_env import BASE_URL
    from fake_llm import LAST_SYSTEM_PROMPT, FakeScriptedChatModel, build_script
    from langchain_core.language_models import BaseChatModel
    from rt import models

    LAST_SYSTEM_PROMPT.report_to = f"{BASE_URL}/control/last-system-prompt"

    def _fake_model(_model_id: str, _kwargs_json: str) -> BaseChatModel:
        return FakeScriptedChatModel(script=build_script())

    models._build = _fake_model

if os.environ.get("E2E_EXIT_WHEN_ORPHANED"):
    # Playwright closes the webServer stdin pipe when its runner exits, as harness.py relies on.
    def _exit_when_orphaned() -> None:
        try:
            sys.stdin.buffer.read()
        except Exception:
            return
        os._exit(0)

    threading.Thread(target=_exit_when_orphaned, daemon=True).start()

from _mda_entry import agent  # noqa: E402

__all__ = ["agent"]
