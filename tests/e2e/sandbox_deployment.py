"""Deploys the E2E's Managed Deep Agents runtime as a sandbox deployment.

With ``E2E_MDA_RUNTIME=sandbox`` the E2E runs every Open SWE thread on a sandbox
deployment of the KVM sandbox harness (smith-go/sandboxes/ci/sandbox_services.py)
instead of on ``langgraph dev`` (``mda-dev.sh``): the controller runs each thread's
program in a sandbox of its own. This deploys it, as a user deploys Robin, with
``mda deploy`` of a copy of the real ``mda/`` project that differs in three ways:

- ``[tool.mda] runtime = "sandbox"``, which makes it a sandbox deployment.
- No ``channels/``: the E2E delivers Slack, GitHub and Linear to the backend itself,
  and ``mda deploy`` would set each channel up as an app.
- The E2E's model (``e2e_program.py``), applied before the agent and its identity
  are built. The program reaches the harness at its guest name
  (``SANDBOX_E2E_GUEST_ROBIN<N>_URL``); as the backend, at a loopback address that
  relays there, since MDA calls a backend endpoint only over https or plain http to
  loopback.

Every thread works in real sandboxes from the stack's own sandbox API, which MDA creates
from the stack's default snapshot: each thread's program in its deployment's sandbox, its
tools in a sandbox of their own. The programs reach the sandbox API at the stack's guest
name (``SANDBOX_E2E_API_GUEST_URL``), and the backends on this machine.

The suite runs as shards side by side, each a harness of its own that a guest
reaches as the guest service ``robin<N>`` (``SANDBOX_E2E_GUEST_SERVICES``). Each
shard has its own deployment, ``open-swe-<N>``, as the program's secrets name its
shard's harness; all deploy at once. Each copy sits beside ``mda/``, so the
relative paths of its local packages resolve.

    uv run --no-project python tests/e2e/sandbox_deployment.py ENV_DIR

writes the exports shard N's backend and Playwright run with to ``ENV_DIR/N.env``,
its harness's port among them. It reads the harness's suite env
(``sandbox-e2e-services env``).
"""

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

E2E = Path(__file__).resolve().parent
OPEN_SWE = E2E.parents[1]
REPO_ROOT = OPEN_SWE.parent
PROJECT = OPEN_SWE / "mda"
# A shard's guest service: robin<N>=<port>, the port its harness listens on.
_SHARD_SERVICE = re.compile(r"robin([1-9][0-9]*)")
E2E_MODULES = (
    "e2e_env.py",
    "e2e_program.py",
    "fake_llm.py",
    "sandbox_service.py",
)
# What the deployment leaves out of the project: its channels, its tests, and what
# a local build or environment leaves behind.
_LEFT_OUT = {
    "channels",
    "tests",
    ".env",
    ".mda",
    ".mda-build",
    ".venv",
    "__pycache__",
    ".pytest_cache",
}
_HOOK = "import e2e_program  # noqa: E402\n\ne2e_program.apply()\n"


# Where the program serves the backend on its loopback, as the harness serves it
# under `langgraph dev`.
BACKEND_RELAY_URL = "http://127.0.0.1:2024"
# The modules that apply the E2E's hooks first: the agent, which the thread program
# loads, and its identity, which the server function loads without it.
_HOOKED = ("agent.py", "identity.py")


def _with_hook(source: str) -> str:
    """A module applying the E2E's hooks first: after its docstring and any
    ``from __future__`` import, which must come first."""
    module = ast.parse(source)
    after = 0
    for node in module.body:
        docstring = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        future = isinstance(node, ast.ImportFrom) and node.module == "__future__"
        if not (docstring or future):
            break
        after = node.end_lineno or after
    lines = source.splitlines(keepends=True)
    return "".join([*lines[:after], "\n", _HOOK, *lines[after:]])


def program_env(robin_url: str) -> dict[str, str]:
    """The deployment's secrets: what the E2E sets for the MDA server in ``mda-dev.sh``
    and ``smith-frontend/robin-e2e/playwright.config.ts``, with the harness at its guest name. ``mda deploy``
    never uploads ``mda dev``'s own ``MDA_LOCAL_DEV``."""
    return {
        "E2E_REAL_SANDBOX": "1",
        "E2E_SANDBOX_API_GUEST_URL": os.environ["SANDBOX_E2E_API_GUEST_URL"],
        # The guest reaches the API over plain HTTP, whose egress proxy drops a
        # WebSocket's Upgrade (only its HTTPS path relays one): commands go over SSE.
        "LANGSMITH_EXPERIMENTAL_FEATURES": "sandbox_sse_exec",
        "E2E_BASE": robin_url,
        "OPEN_SWE_BACKEND_URL": BACKEND_RELAY_URL,
        "E2E_BACKEND_RELAY_TO": robin_url,
        # The program's own scratch space.
        "E2E_TMP": "/tmp/open-swe-e2e",
        "E2E_BUSY_HOLD_SECONDS": "8",
        "FF_TRANSCRIPT_API": "true",
    }


def shards() -> dict[int, str]:
    """Each shard's number and its harness's port, from the guest services."""
    found: dict[int, str] = {}
    for pair in os.environ.get("SANDBOX_E2E_GUEST_SERVICES", "").split(","):
        name, _, port = pair.strip().partition("=")
        if match := _SHARD_SERVICE.fullmatch(name):
            found[int(match[1])] = port
    if sorted(found) != list(range(1, len(found) + 1)):
        raise SystemExit(f"SANDBOX_E2E_GUEST_SERVICES names no robin1..robinN: {sorted(found)}")
    return found


def build(shard: int, robin_url: str) -> Path:
    """The project copy ``mda deploy`` deploys for ``shard``."""
    copy = OPEN_SWE / f".e2e-mda-sandbox-{shard}"
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(PROJECT, copy, ignore=lambda _dir, names: [n for n in names if n in _LEFT_OUT])
    for name in E2E_MODULES:
        shutil.copy2(E2E / name, copy / name)
    pyproject = copy / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + '\n[tool.mda]\nruntime = "sandbox"\n')
    for name in _HOOKED:
        module = copy / name
        module.write_text(_with_hook(module.read_text()))
    env = program_env(robin_url)
    (copy / ".env").write_text("".join(f"{key}={value}\n" for key, value in env.items()))
    return copy


def deploy(project: Path, name: str) -> dict:
    """``mda deploy`` of ``project`` to the harness (``mda_deploy.py``) as ``name``: the
    deployment."""
    output = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "python",
            str(REPO_ROOT / "smith-go/sandboxes/ci/mda_deploy.py"),
            "deploy",
            str(project),
            name,
        ],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    return json.loads(output)


def deploy_shard(env_dir: Path, shard: int, port: str) -> None:
    """Deploys ``shard``'s agent and writes its exports to ``env_dir/<shard>.env``."""
    robin_url = os.environ[f"SANDBOX_E2E_GUEST_ROBIN{shard}_URL"]
    name = f"open-swe-{shard}"
    deployment = deploy(build(shard, robin_url), name)
    exports = {
        "E2E_REAL_SANDBOX": "1",
        # The backend reaches the sandbox API on this machine, as the key the deployment
        # was made with, whose workspace holds the sandboxes MDA creates.
        "E2E_SANDBOX_API_ENDPOINT": os.environ["LANGSMITH_ENDPOINT"],
        "E2E_SANDBOX_API_KEY": os.environ["SANDBOX_E2E_DEPLOYMENTS_API_KEY"],
        "E2E_GUEST_BASE": robin_url,
        "E2E_PORT": port,
        "E2E_MDA_RUNTIME": "sandbox",
        "E2E_MDA_DEPLOYMENT_ID": deployment["id"],
        # The controller serves the deployment's API; the backend calls it as MDA's.
        "MDA_RUNTIME_URL": deployment["source_config"]["custom_url"],
        "MDA_RUNTIME_API_KEY": os.environ["SANDBOX_E2E_DEPLOYMENTS_API_KEY"],
    }
    (env_dir / f"{shard}.env").write_text(
        "".join(f"export {key}={shlex.quote(value)}\n" for key, value in exports.items())
    )
    print(f"Deployed {name} as {deployment['id']} at {exports['MDA_RUNTIME_URL']}")


def main() -> None:
    env_dir = Path(sys.argv[1])
    env_dir.mkdir(parents=True, exist_ok=True)
    found = shards()
    with ThreadPoolExecutor(len(found)) as pool:
        for done in [pool.submit(deploy_shard, env_dir, n, p) for n, p in found.items()]:
            done.result()


if __name__ == "__main__":
    main()
