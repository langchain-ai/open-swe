import asyncio
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from unittest.mock import MagicMock

import pytest
from deepagents.backends.local_shell import LocalShellBackend
from deepagents.backends.protocol import SandboxBackendProtocol
from pydantic import JsonValue
from rt.sandbox_setup import Boot, SandboxSetup, SandboxUnavailableError
from runtime_api.sandbox_setup import GitIdentity

_IDENTITY: Final = GitIdentity(name="Test", email="test@example.com")


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(path: Path, content: str) -> str:
    (path / "file").write_text(content)
    _git("-C", str(path), "add", "file")
    _git("-C", str(path), "commit", "-m", content)
    return _git("-C", str(path), "rev-parse", "HEAD")


def _preloaded(tmp_path: Path, name: str, origin: str) -> tuple[Path, str]:
    """A checkout under ``workspace/`` as an image preloads it, whose GitHub origin has
    since moved one commit ahead; returns it and origin's new head."""
    upstream = tmp_path / "upstream" / f"{name}.git"
    _git("init", "--bare", "-b", "main", str(upstream))
    author = tmp_path / "author" / name
    _git("clone", str(upstream), str(author))
    _commit(author, "initial")
    _git("-C", str(author), "push", "origin", "main")
    checkout = tmp_path / "workspace" / name
    _git("clone", str(upstream), str(checkout))
    _git("-C", str(checkout), "remote", "set-url", "origin", origin)
    # Reach the local upstream wherever the checkout's origin names GitHub.
    _git("-C", str(checkout), "config", f"url.{upstream}.insteadOf", origin)
    head = _commit(author, "upstream moved")
    _git("-C", str(author), "push", "origin", "main")
    return checkout, head


async def test_a_new_sandbox_fast_forwards_only_a_clean_default_branch_of_the_threads_repo(
    tmp_path: Path,
) -> None:
    clean, upstream_head = _preloaded(tmp_path, "clean", "https://github.com/Org/clean.git")
    preloaded_head = _git("-C", str(clean), "rev-parse", "--short", "HEAD")
    dirty, _ = _preloaded(tmp_path, "dirty", "git@github.com:org/dirty.git")
    (dirty / "file").write_text("uncommitted")
    branched, _ = _preloaded(tmp_path, "branched", "https://github.com/org/branched")
    _git("-C", str(branched), "checkout", "-b", "work")
    diverged, _ = _preloaded(tmp_path, "diverged", "https://github.com/org/diverged.git")
    local_head = _commit(diverged, "local work")
    fork, _ = _preloaded(tmp_path, "fork", "https://github.com/someone/fork.git")
    # The image wrote a file the checkout ignores, which the default branch has since tracked.
    ignored, _ = _preloaded(tmp_path, "ignored", "https://github.com/org/ignored.git")
    (ignored / ".git" / "info" / "exclude").write_text("config.local.json\n")
    (ignored / "config.local.json").write_text("image setup")
    author = tmp_path / "author" / "ignored"
    (author / "config.local.json").write_text("tracked")
    _git("-C", str(author), "add", "config.local.json")
    _git("-C", str(author), "commit", "-m", "track config")
    _git("-C", str(author), "push", "origin", "main")
    before = {
        path: _git("-C", str(path), "rev-parse", "HEAD")
        for path in (dirty, branched, fork, ignored)
    }

    result = await LocalShellBackend(virtual_mode=False).aexecute(
        SandboxSetup.refresh_command(
            [
                "org/clean",
                "org/dirty",
                "org/branched",
                "org/diverged",
                "org/fork",
                "org/ignored",
                "org/absent",
            ],
            work_dir=str(tmp_path / "workspace"),
        ),
        timeout=60,
    )

    assert result.exit_code == 0
    assert _git("-C", str(clean), "rev-parse", "HEAD") == upstream_head
    assert _git("-C", str(diverged), "rev-parse", "HEAD") == local_head
    assert {path: _git("-C", str(path), "rev-parse", "HEAD") for path in before} == before
    assert (dirty / "file").read_text() == "uncommitted"
    assert _git("-C", str(branched), "branch", "--show-current") == "work"
    assert (ignored / "config.local.json").read_text() == "image setup"
    assert result.output.splitlines() == [
        f"org/clean: main at {_git('-C', str(clean), 'rev-parse', '--short', 'HEAD')}, was {preloaded_head}",
        "org/dirty: skipped, uncommitted changes",
        "org/branched: skipped, not on main",
        "org/diverged: skipped, cannot fast-forward main",
        "org/fork: skipped, origin is another repository",
        "org/ignored: skipped, cannot fast-forward main",
        "org/absent: skipped, no checkout",
    ]


def _sandbox(refresh: object) -> MagicMock:
    """A booted sandbox whose readying succeeds and whose refresh answers ``refresh``."""
    sandbox = MagicMock(spec=SandboxBackendProtocol)

    async def execute(command: str, timeout: int | None = None) -> object:  # noqa: ARG001
        if "refresh()" not in command:
            return MagicMock(exit_code=0, output="")
        if isinstance(refresh, BaseException):
            raise refresh
        return MagicMock(exit_code=0, output=refresh)

    sandbox.aexecute.side_effect = execute
    return sandbox


async def test_the_agent_hears_once_what_the_refresh_did_and_reads_wait_for_it() -> None:
    gate = asyncio.Event()
    sandbox = _sandbox("org/repo: main at b2, was a1\nnoise\n")
    setup = SandboxSetup()
    traced: list[Mapping[str, JsonValue]] = []

    async def boot() -> Boot:
        await gate.wait()
        return MagicMock(error=None)

    setup.start(sandbox, _IDENTITY, boot, refresh=["Org/Repo"], record=traced.append)

    # A read waits for the refresh, and the agent hears nothing before it ends.
    assert setup.refreshes
    assert setup.refresh_report() is None
    gate.set()
    await setup.done()
    assert setup.refresh_report() == ["org/repo: main at b2, was a1"]
    assert setup.refresh_report() is None
    assert traced == [{"robin_checkout_refresh": ["org/repo: main at b2, was a1"]}]


async def test_a_failed_refresh_tells_the_agent_its_checkouts_were_left() -> None:
    setup = SandboxSetup()
    setup.start(_sandbox(TimeoutError()), _IDENTITY, refresh=["org/repo"])

    await setup.done()

    assert setup.refresh_report() == ["org/repo: skipped, refresh failed"]


async def test_failed_git_setup_does_not_leave_the_sandbox_ready_for_writes() -> None:
    sandbox = _sandbox("")
    sandbox.aexecute.side_effect = None
    sandbox.aexecute.return_value = MagicMock(exit_code=1, output="cannot write git config")
    setup = SandboxSetup()
    setup.start(sandbox, _IDENTITY)

    with pytest.raises(SandboxUnavailableError, match="cannot write git config"):
        await setup.done()


def test_a_bad_work_dir_does_not_prevent_writing_git_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "workspace"
    work_dir.touch()
    monkeypatch.setattr("rt.sandbox_setup.WORK_DIR", str(work_dir))
    config = tmp_path / "gitconfig"

    result = subprocess.run(
        ["sh", "-c", SandboxSetup.command(_IDENTITY)],
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(config)},
        check=True,
        capture_output=True,
        text=True,
    )

    assert "Cannot prepare sandbox work directory" in result.stderr
    assert _git("config", "--file", str(config), "user.email") == _IDENTITY.email
    assert _git("config", "--file", str(config), "user.name") == _IDENTITY.name


def test_git_identity_setup_skips_write_when_matching_and_fails_closed_when_differing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    monkeypatch.setattr("rt.sandbox_setup.WORK_DIR", str(work_dir))
    config = tmp_path / "gitconfig"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}

    subprocess.run(["sh", "-c", SandboxSetup.command(_IDENTITY)], env=env, check=True)
    # Block writes to the config file (simulating a full disk or lock failure).
    (tmp_path / "gitconfig.lock").touch()

    matching = subprocess.run(
        ["sh", "-c", SandboxSetup.command(_IDENTITY)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert matching.returncode == 0

    differing = subprocess.run(
        ["sh", "-c", SandboxSetup.command(GitIdentity(name="Other", email="other@example.com"))],
        env=env,
        capture_output=True,
        text=True,
    )
    assert differing.returncode != 0


@pytest.mark.parametrize("recover", [True, False])
async def test_cached_boot_failure_retries_once_and_runs_setup_on_recovery(recover: bool) -> None:
    attempts = 0
    boot_gate = asyncio.Event()

    async def boot() -> Boot:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return MagicMock(error="ResourceTimeoutError: not ready after 120s")
        await boot_gate.wait()
        return MagicMock(error=None if recover else "ResourceTimeoutError: still stopped")

    sandbox = _sandbox("org/repo: main at b2, was a1\n")
    setup = SandboxSetup()
    setup.start(sandbox, _IDENTITY, boot, refresh=["org/repo"])

    # Passive background waiter observes the initial failure without burning the retry.
    with pytest.raises(SandboxUnavailableError, match="not ready after 120s"):
        await setup.done(retry=False)
    assert attempts == 1

    # Concurrent real callers share a single retry attempt.
    first = asyncio.create_task(setup.done())
    second = asyncio.create_task(setup.done())
    await asyncio.sleep(0)
    boot_gate.set()

    if recover:
        await asyncio.gather(first, second)
        assert attempts == 2
        assert setup.refresh_report() == ["org/repo: main at b2, was a1"]
        await setup.booted()
        assert attempts == 2
    else:
        for task in (first, second):
            with pytest.raises(SandboxUnavailableError, match="still stopped"):
                await task
        assert attempts == 2
        # Does not retry a second time after the single retry failed.
        with pytest.raises(SandboxUnavailableError, match="still stopped"):
            await setup.booted()
        assert attempts == 2


@pytest.mark.parametrize("recover", [True, False])
async def test_git_identity_setup_retries_one_execution_error(recover: bool) -> None:
    sandbox = _sandbox("")
    sandbox.aexecute.side_effect = [
        TimeoutError(),
        MagicMock(exit_code=0, output="") if recover else TimeoutError(),
    ]
    setup = SandboxSetup()
    setup.start(sandbox, _IDENTITY)

    if recover:
        await setup.done()
    else:
        with pytest.raises(
            SandboxUnavailableError, match="Could not configure the sandbox Git identity"
        ):
            await setup.done()
    assert sandbox.aexecute.await_count == 2


async def test_a_sandbox_without_a_refresh_tells_the_agent_nothing() -> None:
    setup = SandboxSetup()
    setup.start(_sandbox(""), _IDENTITY)

    await setup.done()

    assert not setup.refreshes
    assert setup.refresh_report() is None


async def test_a_refresh_skips_untracked_files_and_says_when_a_step_ran_out_of_time(
    tmp_path: Path,
) -> None:
    untracked, upstream_head = _preloaded(tmp_path, "untracked", "https://github.com/org/untracked")
    (untracked / "notes.txt").write_text("the agent's scratch file")
    slow, _ = _preloaded(tmp_path, "slow", "https://github.com/org/slow")
    slow_head = _git("-C", str(slow), "rev-parse", "HEAD")
    # A `timeout` whose status read in the slow checkout runs out of time, as `timeout` reports it.
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "timeout").write_text(
        '#!/bin/sh\nshift\ncase "$PWD $*" in *slow*status*) exit 124 ;; esac\nexec "$@"\n'
    )
    (stubs / "timeout").chmod(0o755)
    command = SandboxSetup.refresh_command(
        ["org/untracked", "org/slow"], work_dir=str(tmp_path / "workspace")
    )

    result = await LocalShellBackend(virtual_mode=False).aexecute(
        f"PATH={stubs}:$PATH\n{command}", timeout=60
    )

    assert _git("-C", str(untracked), "rev-parse", "HEAD") == upstream_head
    assert (untracked / "notes.txt").read_text() == "the agent's scratch file"
    assert _git("-C", str(slow), "rev-parse", "HEAD") == slow_head
    assert result.output.splitlines()[1:] == ["org/slow: skipped, status timed out"]
