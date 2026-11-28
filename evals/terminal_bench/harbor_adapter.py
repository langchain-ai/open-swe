"""Harbor adapter that runs Robin on Terminal-Bench tasks by attaching each task's sandbox to Robin.

Harbor creates the task's LangSmith sandbox with the `robin.external=true` label, and the `robin`
CLI, running beside Harbor, starts a Robin thread with that sandbox attached (`--sandbox`). Robin's
backend then runs every command in the task's sandbox itself, where the task's verifier grades it
afterwards. Robin itself runs unchanged on the backend the CLI points at.

Nothing of Robin's enters the task's sandbox: no CLI, no key, and no proxy rule, so the task's
network policy is the one Harbor set.
"""

import asyncio
import io
import logging
import os
import platform
import re
import shlex
import signal
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from typing import ClassVar, override
from urllib.parse import urlparse

from harbor.agents.base import BaseAgent
from harbor.agents.options import AgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.environments.langsmith import LangSmithEnvironment
from harbor.models.agent.context import AgentContext
from langsmith.sandbox import (
    ResourceCreationError,
    ResourceNotFoundError,
    ResourceTimeoutError,
    SandboxClient,
    SandboxClientError,
)
from pydantic import Field


class _TrialLogForwarder(logging.Handler):
    """Routes `langsmith.sandbox` warnings from the current asyncio task into its trial log."""

    _target: ClassVar[ContextVar[logging.Logger | None]] = ContextVar(
        "robin_sandbox_trial_logger", default=None
    )
    _installed: ClassVar[bool] = False

    def emit(self, record: logging.LogRecord) -> None:
        if (target := self._target.get()) is not None:
            target.handle(record)
        elif not logging.root.handlers and logging.lastResort is not None:
            logging.lastResort.handle(record)

    @classmethod
    @contextmanager
    def capture(cls, logger: logging.Logger) -> Iterator[None]:
        if not cls._installed:
            logging.getLogger("langsmith.sandbox").addHandler(cls(level=logging.WARNING))
            cls._installed = True
        token = cls._target.set(logger)
        try:
            yield
        finally:
            cls._target.reset(token)


class RobinSandbox(LangSmithEnvironment):
    """Harbor's LangSmith environment, with the label Robin requires before it attaches a sandbox
    it didn't create. The sandbox API only takes labels at creation."""

    LABELS: ClassVar[dict[str, str]] = {"robin.external": "true"}
    # Harbor 0.24's grace on a command's own timeout before it gives up waiting.
    EXEC_TIMEOUT_GRACE_SECONDS = 10

    def __init__(self, *args: object, **kwargs: object) -> None:
        # CI creates task sandboxes with the Robin service key, not the tracing key it gives
        # Harbor; locally, Harbor's own LANGSMITH_API_KEY creates them.
        if key := os.environ.get("ROBIN_EVAL_SANDBOX_API_KEY"):
            kwargs.setdefault("api_key", key)
        # Harbor constructs every trial's environment before Trial.run()'s error handling, so a
        # RuntimeError here aborts the whole job instead of failing just the unsupported trial.
        # Defer unsupported-capability checks into start() so compatible trials still run.
        self._deferred_validation_error: str | None = None
        super().__init__(*args, **kwargs)
        if self._compose_mode and self._deferred_validation_error is None:
            # Robin runs commands in the sandbox itself, not in a compose service inside it.
            self._deferred_validation_error = "Robin can't run a docker-compose task"

    def _defer_validation(self, validate: Callable[[], None]) -> None:
        try:
            validate()
        except RuntimeError as error:
            if self._deferred_validation_error is None:
                self._deferred_validation_error = str(error)

    @override
    def _validate_gpu_support(self) -> None:
        self._defer_validation(super()._validate_gpu_support)

    @override
    def _validate_tpu_support(self) -> None:
        self._defer_validation(super()._validate_tpu_support)

    @override
    def _validate_windows_support(self) -> None:
        self._defer_validation(super()._validate_windows_support)

    @override
    async def start(self, force_build: bool) -> None:
        if self._deferred_validation_error is not None:
            raise RuntimeError(self._deferred_validation_error)
        await super().start(force_build=force_build)

    @property
    def sandbox_name(self) -> str:
        return self._sandbox_name

    @property
    def env_names(self) -> list[str]:
        """The variables Harbor sets on each of its own commands (the task's `[environment].env`
        and the job's), which Robin's commands, run by its backend, never get."""
        return sorted(self._startup_env())

    # LangSmith rejects a sandbox whose memory is far from 4 GiB per vCPU; within 2-6 GiB it
    # accepts it without a warning. Some tasks declare a shape outside that band
    # (gsea-proteomics: 4 vCPUs, 4 GiB). Raise whichever resource is short so the task never
    # gets less CPU or memory than it declared.
    MIN_MEM_BYTES_PER_VCPU: ClassVar[int] = 2 * 1024**3
    MAX_MEM_BYTES_PER_VCPU: ClassVar[int] = 6 * 1024**3
    # Stale provisioning marks a sandbox `stopped`, and nothing in recovery restarts it. Treat
    # `stopped` and `deleting` alongside `failed` as terminal rather than polling until timeout.
    TERMINAL_RECOVERY_STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"failed", "stopped", "deleting"}
    )

    @override
    def _create_sandbox_payload(self, snapshot_name: str | None) -> dict[str, object]:
        payload = super()._create_sandbox_payload(snapshot_name)
        vcpus, mem_bytes = payload.get("vcpus"), payload.get("mem_bytes")
        if isinstance(vcpus, int) and isinstance(mem_bytes, int) and vcpus > 0 and mem_bytes > 0:
            if mem_bytes < vcpus * self.MIN_MEM_BYTES_PER_VCPU:
                payload["mem_bytes"] = vcpus * self.MIN_MEM_BYTES_PER_VCPU
            elif mem_bytes > vcpus * self.MAX_MEM_BYTES_PER_VCPU:
                payload["vcpus"] = (
                    mem_bytes + self.MAX_MEM_BYTES_PER_VCPU - 1
                ) // self.MAX_MEM_BYTES_PER_VCPU
        return payload

    # Harbor 0.24's `_create_sandbox`, plus `labels`; Harbor has no option for them. The SDK
    # resends a create that got a 502-504, and when the first one went through anyway, the resend
    # gets a 409 for the name. The name is this trial's own, so the sandbox that holds it is the
    # one the first request made, with the same payload: it's reused once ready. One that never
    # gets ready is deleted, and the trial fails as though the first create had; a new one can't
    # take the name until the deletion finishes.
    @override
    def _create_sandbox(self, snapshot_name: str | None) -> object:
        client = self._create_sandbox_client()
        started_at = time.monotonic()
        try:
            try:
                return self._post_sandbox(client, snapshot_name)
            except SandboxClientError as error:
                # The SDK raises its base error for a 409 on create; its subclasses are other failures.
                if type(error) is not SandboxClientError:
                    raise
                headers = self._langsmith_client_headers()
                status = self._get_existing_sandbox_status(client, headers)
                if status is None:
                    raise
            self.logger.warning(
                "LangSmith sandbox %s already exists: a resent create request found the one the "
                "first made. Reusing it once it's ready.",
                self._sandbox_name,
            )
            deadline = started_at + self._recovery_timeout_seconds()
            try:
                return self._wait_for_existing_sandbox(
                    client, initial_status=status, deadline=deadline, headers=headers
                )
            except (ResourceCreationError, ResourceTimeoutError):
                self._delete_abandoned_sandbox(client, headers)
                raise
        finally:
            client.close()

    def _recovery_timeout_seconds(self) -> float:
        timeout = float(self._startup_timeout_seconds)
        build_timeout = getattr(getattr(self, "task_env_config", None), "build_timeout_sec", None)
        if isinstance(build_timeout, (int, float)) and build_timeout > 0:
            # Stay inside Harbor's environment-start timeout so failed recovery can delete the
            # sandbox before Harbor cancels start() and orphans this worker thread.
            timeout = min(timeout, max(1.0, float(build_timeout) - self.EXEC_TIMEOUT_GRACE_SECONDS))
        return timeout

    def _get_existing_sandbox_status(
        self, client: SandboxClient, headers: dict[str, str] | None
    ) -> object | None:
        try:
            return client.get_sandbox_status(self._sandbox_name, headers=headers)
        except ResourceNotFoundError:
            return None

    def _wait_for_existing_sandbox(
        self,
        client: SandboxClient,
        *,
        initial_status: object,
        deadline: float,
        headers: dict[str, str] | None,
    ) -> object:
        poll_interval = float(getattr(self, "_poll_interval_seconds", 1.0))
        status = initial_status
        while True:
            state = getattr(status, "status", None)
            if state == "ready":
                return client.get_sandbox(self._sandbox_name, headers=headers)
            if state in self.TERMINAL_RECOVERY_STATUSES:
                message = getattr(status, "status_message", None)
                raise ResourceCreationError(
                    message
                    or f"Sandbox '{self._sandbox_name}' entered {state!r} during provisioning",
                    resource_type="sandbox",
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ResourceTimeoutError(
                    f"Sandbox '{self._sandbox_name}' not ready within recovery deadline",
                    resource_type="sandbox",
                    last_status=state,
                )
            time.sleep(min(poll_interval, remaining))
            status = client.get_sandbox_status(self._sandbox_name, headers=headers)

    def _delete_abandoned_sandbox(
        self, client: SandboxClient, headers: dict[str, str] | None
    ) -> None:
        try:
            client.delete_sandbox(self._sandbox_name, headers=headers)
        except ResourceNotFoundError:
            return
        except SandboxClientError as error:
            self.logger.warning(
                "Failed to delete unready LangSmith sandbox %s: %s",
                self._sandbox_name,
                error,
            )

    def _post_sandbox(self, client: SandboxClient, snapshot_name: str | None) -> object:
        payload = self._create_sandbox_payload(snapshot_name)
        return client.create_sandbox(
            snapshot_id=payload.get("snapshot_id"),
            snapshot_name=payload.get("snapshot_name"),
            name=payload["name"],
            timeout=self._startup_timeout_seconds,
            idle_ttl_seconds=payload["idle_ttl_seconds"],
            delete_after_stop_seconds=payload["delete_after_stop_seconds"],
            vcpus=payload.get("vcpus"),
            mem_bytes=payload.get("mem_bytes"),
            fs_capacity_bytes=payload.get("fs_capacity_bytes"),
            proxy_config=payload.get("proxy_config"),
            labels=self.LABELS,
            headers=self._langsmith_client_headers(),
        )

    # Harbor 0.24's `_run_sandbox_command`, except that a dropped connection doesn't kill the
    # command: Harbor's `kill_on_disconnect=True` cut verifiers off mid-run, leaving no reward
    # file. The handle reconnects to the command instead, and its own timeout still bounds it.
    @override
    async def _run_sandbox_command(
        self, command: str, *, cwd: str | None, env: dict[str, str] | None, timeout_sec: int
    ) -> object:
        client = self._create_async_sandbox_client()
        try:
            sandbox = self._async_sandbox_from_state(client)
            with _TrialLogForwarder.capture(self.logger):
                async with asyncio.timeout(
                    None if timeout_sec <= 0 else timeout_sec + self.EXEC_TIMEOUT_GRACE_SECONDS
                ):
                    handle = await sandbox.run(
                        command,
                        timeout=timeout_sec,
                        cwd=cwd,
                        env=env,
                        idle_timeout=-1,
                        kill_on_disconnect=False,
                        ttl_seconds=max(600, timeout_sec + 60),
                        headers=self._langsmith_client_headers(),
                        wait=False,
                    )
                    # The result is read in a task of its own, so a cancelled wait leaves the
                    # command's stream open to carry the kill: closing it no longer kills the command.
                    result = asyncio.ensure_future(handle.result)
                    try:
                        return await asyncio.shield(result)
                    except BaseException:
                        await self._bounded_command_cleanup(
                            handle.kill(), "Failed to kill abandoned LangSmith sandbox command"
                        )
                        result.cancel()
                        await self._bounded_command_cleanup(
                            asyncio.gather(result, return_exceptions=True),
                            "Failed to stop reading an abandoned LangSmith sandbox command",
                        )
                        raise
        finally:
            await self._bounded_command_cleanup(
                client.aclose(), "Failed to close LangSmith async sandbox client"
            )


class RobinOptions(AgentOptions):
    version: str | None = Field(
        default=None,
        description="The robin release to run (`desktop-v<version>`); the pinned one when unset.",
    )
    effort: str | None = Field(
        default=None,
        description="Reasoning effort for the job's model; the backend honors --model only with it.",
    )
    sha256: str | None = Field(
        default=None,
        description="SHA-256 of the release tarball for this machine, for a version other than "
        "the pinned one.",
    )
    workdir: str | None = Field(
        default=None,
        description="Directory Robin works in; the image's WORKDIR when unset.",
    )
    personal_key: bool = Field(
        default=False,
        description="Accept a personal access token: every task runs as its owner, on their usage.",
    )


class RobinAgent(BaseAgent):
    """Runs `robin run --sandbox <task sandbox>` beside Harbor, with the task's instruction as its
    prompt. A multi-step task's later steps continue that thread (`robin run --thread`), as a
    person's follow-up would."""

    options_model = RobinOptions

    RELEASES = "https://github.com/langchain-ai/open-swe/releases/download"
    # The first build with `--sandbox`, which attaches an external sandbox.
    PINNED_VERSION = "0.3.20-nightly.20261119232528"
    # robin-SHA256SUMS of desktop-v0.3.20-nightly.20261119232528.
    PINNED_SHA256: ClassVar[dict[str, str]] = {
        "darwin-arm64": "9d7fd91043ff42499bfbd04095b7e67006951a4747c40f591f3d7494cba3fb31",
        "darwin-x64": "9e97166f677f08600ed3e3fdeb29e722216872c9fcd88c71d261922b14b6ecde",
        "linux-arm64": "2758ab564e48a9a6dd98b99e440caac5d6415dccc7ab89a3875a0728ef5d96e7",
        "linux-x64": "1c9780d067c87b7d90b78ba23dabfffda7e41becbc98794a093bfbb2daec8943",
    }
    ARCHES: ClassVar[dict[str, str]] = {
        "x86_64": "x64",
        "amd64": "x64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    # The benchmark's own names, so a shell running it never repoints the person's robin.
    BACKEND_ENV = "ROBIN_EVAL_BACKEND_URL"
    KEY_ENV = "ROBIN_EVAL_API_KEY"
    # Robin runs a LangSmith service key as its workspace's bot, which starts system threads;
    # a personal access token would run every task as that person, on their model usage.
    SERVICE_KEY_PREFIX = "lsv2_sk_"
    SCHEME = re.compile(r"^https?://", re.IGNORECASE)

    STDOUT = "robin.stdout"
    STDERR = "robin.stderr"
    # The CLI prints the thread's URL on stdout once the backend accepted the run.
    THREAD_LINE = re.compile(r"^(https?://\S+/agents/\S+)$", re.MULTILINE)
    # Robin stopped to ask a question: an answer the verifier still grades.
    INTERRUPTED = re.compile(r"^robin: run interrupted;", re.MULTILINE)
    # Long enough for the CLI to cancel the remote run and its workers after SIGINT.
    STOP_GRACE_SEC = 30
    # The thread can still read as busy for a moment after the CLI returns, which refuses a
    # follow-up from a service key; it is sent again until the thread takes it, for a minute.
    BUSY = re.compile(r"HTTP 409: thread is already running")
    BUSY_WAIT_SEC = 5
    BUSY_TRIES = 12

    # One download per Harbor process, shared by its trials.
    _binary: ClassVar[dict[str, Path]] = {}
    _download_lock: ClassVar[asyncio.Lock | None] = None

    options: RobinOptions
    # The thread the first step started, which later steps continue.
    thread_id: str | None = None

    @staticmethod
    @override
    def name() -> str:
        return "robin"

    @override
    def version(self) -> str | None:
        return self.release

    @property
    def release(self) -> str:
        return self.options.version or self.PINNED_VERSION

    def key(self) -> str:
        """The key the CLI authenticates with, from the environment `harbor-runner` loads it into."""
        key = os.environ.get(self.KEY_ENV, "")
        if not key:
            raise RuntimeError(f"Set {self.KEY_ENV} in the environment")
        if not self.options.personal_key and not key.startswith(self.SERVICE_KEY_PREFIX):
            raise RuntimeError(
                f"{self.KEY_ENV} must be a LangSmith service key (lsv2_sk_…) from the Robin "
                "deployment's workspace, so tasks run as its bot rather than as a person; "
                "`--ak personal_key=true` accepts a personal access token"
            )
        return key

    def backend(self) -> str:
        """The backend's origin, read as the CLI reads it: a bare host means `https://`. It must be
        HTTPS, so the key never crosses the wire in the clear."""
        given = os.environ.get(self.BACKEND_ENV, "").strip().rstrip("/")
        if not given:
            raise RuntimeError(f"Set {self.BACKEND_ENV} in the environment")
        url = urlparse(given if self.SCHEME.match(given) else f"https://{given}")
        if (
            url.scheme.lower() != "https"
            or not url.hostname
            or url.path
            or url.query
            or url.fragment
        ):
            raise RuntimeError(f"{self.BACKEND_ENV} must be an https:// origin, got {given!r}")
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        return f"https://{host}" + (f":{url.port}" if url.port else "")

    def cli_env(self) -> dict[str, str]:
        """Only what the CLI needs, so nothing else from Harbor's environment reaches it."""
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", tempfile.gettempdir()),
            "OPEN_SWE_BACKEND_URL": self.backend(),
            "OPEN_SWE_API_KEY": self.key(),
        }

    @classmethod
    def target(cls) -> str:
        """This machine's build name, as the release names its tarballs."""
        system = platform.system().lower()
        arch = cls.ARCHES.get(platform.machine().lower())
        if system not in ("linux", "darwin") or arch is None:
            raise RuntimeError(f"robin ships no build for {platform.system()} {platform.machine()}")
        return f"{system}-{arch}"

    def fetch(self, url: str) -> bytes:
        with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 (fixed https URL)
            return response.read()

    def expected_sha256(self, base: str, tarball: str) -> str:
        if self.options.sha256:
            return self.options.sha256.removeprefix("sha256:")
        if self.release == self.PINNED_VERSION:
            return self.PINNED_SHA256[self.target()]
        sums = self.fetch(f"{base}/robin-SHA256SUMS").decode()
        for line in sums.splitlines():
            digest, _, name = line.partition("  ")
            if name == tarball:
                return digest
        raise RuntimeError(f"robin-SHA256SUMS of {self.release} lists no {tarball}")

    def download(self, destination: Path) -> None:
        """Fetches the release tarball, checks its digest, and unpacks `robin` into place."""
        tarball = f"robin-{self.target()}.tar.gz"
        base = f"{self.RELEASES}/desktop-v{self.release}"
        data = self.fetch(f"{base}/{tarball}")
        expected = self.expected_sha256(base, tarball)
        if sha256(data).hexdigest() != expected:
            raise RuntimeError(f"{tarball} of {self.release} doesn't match sha256 {expected}")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            member = tar.extractfile("robin")
            if member is None:
                raise RuntimeError(f"{tarball} has no robin binary")
            destination.write_bytes(member.read())
        destination.chmod(0o700)

    async def binary(self) -> Path:
        cls = type(self)
        if cls._download_lock is None:
            cls._download_lock = asyncio.Lock()
        async with cls._download_lock:
            if (path := cls._binary.get(self.release)) is None:
                # A fresh owner-only directory, so nothing another user left in the shared
                # temp dir is ever run in place of the checked download.
                staging = await asyncio.to_thread(tempfile.mkdtemp, prefix="robin-cli-")
                path = Path(staging) / "robin"
                await asyncio.to_thread(self.download, path)
                cls._binary[self.release] = path
            return path

    async def robin_model(self) -> str | None:
        """The job's model as Robin names it: `anthropic/claude-x` is `anthropic:claude-x`."""
        if not self.model_name:
            if self.options.effort:
                # Harbor drops `-m` for an agent defined in `-c`'s config; naming the agent on the
                # command line (`--agent harbor_adapter:RobinAgent`) is what applies it.
                raise ValueError(
                    "An effort was set but no model reached the agent; pass "
                    "`--agent harbor_adapter:RobinAgent -m <model>`"
                )
            return None
        if not self.options.effort:
            raise ValueError(
                "Robin ignores a model without an effort; set the agent's `effort` kwarg"
            )
        provider, slash, model = self.model_name.partition("/")
        return f"{provider}:{model}" if slash and ":" not in self.model_name else self.model_name

    @override
    async def setup(self, environment: BaseEnvironment) -> None:
        if not isinstance(environment, RobinSandbox):
            raise RuntimeError(
                "Robin attaches only to `harbor_adapter:RobinSandbox` environments "
                "(job.yaml `environment.import_path`)"
            )
        if names := environment.env_names:
            raise RuntimeError(
                f"The task sets {', '.join(names)} for Harbor's commands, but Robin's commands "
                "wouldn't get them, so it would be graded on a different environment"
            )
        robin = await self.binary()
        # Fails the trial's setup, not its run, when the backend or key is wrong.
        check = await asyncio.create_subprocess_exec(
            str(robin),
            "auth",
            "status",
            env=self.cli_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await check.communicate()
        if check.returncode != 0:
            raise RuntimeError(f"robin auth status failed: {output.decode().strip()[-500:]}")

    async def workdir(self, environment: BaseEnvironment) -> str:
        """The option, or the directory a command starts in: the image's WORKDIR."""
        if self.options.workdir:
            return self.options.workdir
        found = await environment.exec(command="pwd")
        if found.return_code != 0 or not (cwd := (found.stdout or "").strip()).startswith("/"):
            raise RuntimeError(f"Could not read the task's working directory: {found.stderr}")
        return cwd

    async def stop(self, process: asyncio.subprocess.Process) -> None:
        """SIGINT makes the CLI cancel the remote run and its workers; waiting for it keeps them
        from running on while the verifier grades the environment."""
        if process.returncode is not None:
            return
        process.send_signal(signal.SIGINT)
        try:
            await asyncio.wait_for(process.wait(), self.STOP_GRACE_SEC)
        except TimeoutError:
            process.kill()
            await process.wait()

    @override
    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        assert isinstance(environment, RobinSandbox)
        argv = [str(await self.binary()), "run"]
        if self.thread_id is not None:
            # The thread keeps its sandbox, so a follow-up names only the thread.
            argv += ["--thread", self.thread_id]
        else:
            argv += [
                "--sandbox",
                environment.sandbox_name,
                "--work-dir",
                await self.workdir(environment),
            ]
        if model := await self.robin_model():
            argv += ["--model", model, "--effort", str(self.options.effort)]
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = self.logs_dir / self.STDOUT
        stderr_path = self.logs_dir / self.STDERR
        self.logger.debug("Running %s", shlex.join(argv))
        for attempt in range(1, self.BUSY_TRIES + 1):
            with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    env=self.cli_env(),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=stdout,
                    stderr=stderr,
                )
                # The prompt goes on stdin, so it is never an argument a process listing shows.
                try:
                    await process.communicate(instruction.encode())
                except asyncio.CancelledError:
                    # Harbor's agent timeout cancels this coroutine; stop the remote run first,
                    # and keep the thread's link, which Harbor saves with the trial all the same.
                    await asyncio.shield(self.stop(process))
                    self.record(context, stdout_path, None)
                    raise
            err = stderr_path.read_text(errors="replace")
            busy = self.thread_id is not None and process.returncode != 0 and self.BUSY.search(err)
            if not busy or attempt == self.BUSY_TRIES:
                break
            await asyncio.sleep(self.BUSY_WAIT_SEC)
        thread = self.record(context, stdout_path, process.returncode)
        if thread is not None and self.thread_id is None:
            self.thread_id = thread.rstrip("/").rsplit("/", 1)[-1]
        # Robin finished, or stopped to ask a question: either way an attempt the verifier grades.
        # Anything else (the backend refused the thread, or the run failed) never was one.
        if thread is None or not (process.returncode == 0 or self.INTERRUPTED.search(err)):
            raise RuntimeError(f"robin exited {process.returncode}: {err.strip()[-500:]}")

    def record(self, context: AgentContext, stdout_path: Path, exit_code: int | None) -> str | None:
        """Notes the run's exit code and Robin's thread on the trial; returns the thread's URL."""
        thread = self.THREAD_LINE.search(stdout_path.read_text(errors="replace"))
        url = thread.group(1) if thread else None
        context.metadata = {
            **(context.metadata or {}),
            "robin_exit_code": exit_code,
            "robin_thread_url": url,
        }
        return url

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Robin's trace is in LangSmith, linked from the thread; Harbor gets no trajectory."""
