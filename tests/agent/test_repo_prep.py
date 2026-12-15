import asyncio
import os
import shlex
import shutil
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from deepagents.backends.protocol import ExecuteResponse, SandboxBackendProtocol

from openswe.review.diff import compute_diff_in_sandbox, materialize_review_diff
from openswe.sandboxes.repo_prep import (
    ReviewRepoPreparationError,
    TrustedSkillFiles,
    materialize_trusted_skills,
    prepare_review_repo,
    prepare_review_repo_or_raise,
)


class _ShellBackend:
    def __init__(self) -> None:
        self.processes: list[asyncio.subprocess.Process] = []

    id = "local-shell"

    async def aexecute(self, command: str, *, timeout: int = 10) -> ExecuteResponse:
        process = await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self.processes.append(process)
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
        return ExecuteResponse(output=output.decode(), exit_code=process.returncode)


class _FakeSandboxBackend:
    def __init__(
        self,
        *,
        exit_code: int = 0,
        raise_exc: bool = False,
        output: str = "",
        outputs: list[str] | None = None,
    ) -> None:
        self._exit_code = exit_code
        self._raise = raise_exc
        self._output = output
        self._outputs = outputs
        self.commands: list[str] = []

    @property
    def id(self) -> str:
        return "fake-sandbox"

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        del timeout
        if self._raise:
            raise RuntimeError("sandbox unreachable")
        self.commands.append(command)
        output = self._output
        if self._outputs is not None:
            output = self._outputs[len(self.commands) - 1]
        return ExecuteResponse(output=output, exit_code=self._exit_code, truncated=False)


async def test_prepare_review_repo_clones_and_checks_out_head() -> None:
    backend = _FakeSandboxBackend()
    ok = await prepare_review_repo(
        cast(SandboxBackendProtocol, backend),
        work_dir="/work",
        repo_owner="acme",
        repo_name="widget",
        head_sha="abc123",
        pr_number=42,
        base_sha="def456",
    )
    assert ok is True
    assert len(backend.commands) == 1
    cmd = backend.commands[0]
    assert "gh repo clone acme/widget" in cmd
    assert "/work/widget/.git" in cmd
    assert "git checkout --force abc123 --quiet" in cmd
    assert "git checkout --force abc123 --quiet 2>/dev/null || true" not in cmd
    assert '[ "$(git rev-parse HEAD)" = abc123 ]' in cmd


async def test_prepare_review_repo_returns_false_on_nonzero_exit() -> None:
    backend = _FakeSandboxBackend(exit_code=1)
    ok = await prepare_review_repo(
        cast(SandboxBackendProtocol, backend),
        work_dir="/work",
        repo_owner="acme",
        repo_name="widget",
        head_sha="abc",
    )
    assert ok is False


async def test_trusted_skill_batch_reads_the_base_not_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = _ShellBackend()
    repo = tmp_path / "repo"
    skill = repo / ".agents/skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("trusted instructions\n")
    linked = skill.parent.with_name("linked") / "SKILL.md"
    linked.parent.mkdir()
    linked.symlink_to("../example/SKILL.md")
    outside = skill.parent.with_name("outside") / "SKILL.md"
    outside.parent.mkdir()
    outside.symlink_to(skill)
    setup = await shell.aexecute(
        f"cd {shlex.quote(str(repo))} && git init -q && git add . && "
        "git -c user.name=Test -c user.email=test@example.com commit -qm base && git rev-parse HEAD"
    )
    assert setup.exit_code == 0, setup.output
    skill.write_text("PR instructions\n")
    head = await shell.aexecute(
        f"cd {shlex.quote(str(repo))} && "
        "git -c user.name=Test -c user.email=test@example.com commit -qam head && git rev-parse HEAD"
    )
    assert head.exit_code == 0, head.output

    backend = cast(SandboxBackendProtocol, shell)
    base = setup.output.strip()
    sources, failed = await materialize_trusted_skills(
        backend, repo_dir=str(repo), trusted_ref=base
    )
    assert not failed
    [source] = sources
    trusted = TrustedSkillFiles(backend, sources, str(repo), base)
    files = await trusted.adownload_files(
        [f"{source}{name}/SKILL.md" for name in ("example", "linked", "outside", "missing")]
    )
    assert [file.content for file in files] == [b"trusted instructions\n"] * 2 + [None, None]
    assert files[2].error == files[3].error == "file_not_found"

    entries: dict[str, str] = {}
    monkeypatch.setattr("langgraph_api.cache.cache_get", AsyncMock(side_effect=entries.get))
    monkeypatch.setattr(
        "langgraph_api.cache.cache_set",
        AsyncMock(side_effect=lambda key, value, _: entries.update({key: value})),
    )
    await trusted.remember_prompt("trusted catalog")
    assert (
        await TrustedSkillFiles(backend, sources, str(repo), base).cached_prompt()
        == "trusted catalog"
    )
    assert (
        await TrustedSkillFiles(backend, sources, str(repo), head.output.strip()).cached_prompt()
        is None
    )


@pytest.mark.parametrize("cancel_old", [False, True])
async def test_overlapping_checkouts_leave_the_newest_head_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_old: bool
) -> None:
    shell = _ShellBackend()
    source = tmp_path / "source"
    setup = await shell.aexecute(
        f"git init -q {shlex.quote(str(source))} && cd {shlex.quote(str(source))} && "
        "git -c user.name=Test -c user.email=test@example.com commit -qm old --allow-empty && "
        "git rev-parse HEAD && "
        "git -c user.name=Test -c user.email=test@example.com commit -qm new --allow-empty && "
        "git rev-parse HEAD"
    )
    assert setup.exit_code == 0, setup.output
    old, new = setup.output.splitlines()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_git = shutil.which("git")
    assert real_git is not None
    git = bin_dir / "git"
    git.write_text(
        '#!/bin/sh\nif [ "$1" = checkout ] && [ "$3" = "$OLD_HEAD" ]; then\n'
        '  touch "$BARRIER/started"\n'
        '  while [ ! -f "$BARRIER/release" ]; do sleep 0.01; done\n'
        "fi\n"
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    git.chmod(0o755)
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\nexec git clone -q --no-checkout "$SOURCE" "${3##*/}"\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("SOURCE", str(source))
    monkeypatch.setenv("BARRIER", str(tmp_path))
    monkeypatch.setenv("OLD_HEAD", old)

    async def prepare(head: str) -> bool:
        return await prepare_review_repo(
            cast(SandboxBackendProtocol, shell),
            work_dir=str(tmp_path / "work"),
            repo_owner="acme",
            repo_name="widget",
            head_sha=head,
        )

    first = asyncio.create_task(prepare(old))
    second: asyncio.Task[bool] | None = None
    try:
        async with asyncio.timeout(5):
            while not (tmp_path / "started").exists():
                await asyncio.sleep(0.01)
        if cancel_old:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        second = asyncio.create_task(prepare(new))
        await asyncio.sleep(0.05)
        assert not second.done()
    finally:
        (tmp_path / "release").touch()
        if not first.cancelled():
            assert await asyncio.wait_for(first, 5) is True
        if second is not None:
            assert await asyncio.wait_for(second, 5) is True
        for process in shell.processes:
            await asyncio.wait_for(process.wait(), 5)
    result = await shell.aexecute(
        f"git -C {shlex.quote(str(tmp_path / 'work/widget'))} rev-parse HEAD"
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == new


@pytest.mark.parametrize("process_status", [0, 1, 2, 127])
async def test_prepare_cleans_stale_locks_only_without_git_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_status: int
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pgrep = bin_dir / "pgrep"
    pgrep.write_text(f"#!/bin/sh\nexit {process_status}\n")
    pgrep.chmod(0o755)
    git = bin_dir / "git"
    git.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = fetch ]; then\n'
        "  if [ -f .git/index.lock ] || [ -f .git/shallow.lock ]; then\n"
        "    echo locks-present >> fetches\n"
        "  else\n"
        "    echo locks-absent >> fetches\n"
        "  fi\n"
        "fi\n"
        '[ "$1" != cat-file ]\n'
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    repo_dir = tmp_path / "widget"
    (repo_dir / ".git").mkdir(parents=True)
    for name in ("index.lock", "shallow.lock"):
        (repo_dir / ".git" / name).touch()
    assert (
        await prepare_review_repo(
            cast(SandboxBackendProtocol, _ShellBackend()),
            work_dir=str(tmp_path),
            repo_owner="acme",
            repo_name="widget",
            head_sha="",
            base_sha="base",
        )
        is True
    )
    expected = "locks-absent" if process_status == 1 else "locks-present"
    assert (repo_dir / "fetches").read_text().splitlines() == [expected]
    for name in ("index.lock", "shallow.lock"):
        assert (repo_dir / ".git" / name).exists() is (process_status != 1)


async def test_reused_checkout_fetches_only_the_pull_requests_commits(tmp_path: Path) -> None:
    shell = _ShellBackend()
    source, clone = tmp_path / "source", tmp_path / "work" / "widget"
    commit = "git -c user.name=Test -c user.email=test@example.com commit -q --allow-empty -m"
    setup = await shell.aexecute(
        f"git init -q -b main {shlex.quote(str(source))} && cd {shlex.quote(str(source))} && "
        f"{commit} base && git rev-parse HEAD && "
        f"git clone -q . {shlex.quote(str(clone))} && "
        f"git checkout -q -b other && {commit} other && git rev-parse HEAD && "
        f"git checkout -q --detach main && {commit} head && git rev-parse HEAD && "
        "git update-ref refs/pull/7/head HEAD"
    )
    assert setup.exit_code == 0, setup.output
    base, other, head = setup.output.split()

    assert await prepare_review_repo(
        cast(SandboxBackendProtocol, shell),
        work_dir=str(tmp_path / "work"),
        repo_owner="acme",
        repo_name="widget",
        head_sha=head,
        pr_number=7,
        base_sha=base,
    )
    result = await shell.aexecute(
        f"cd {shlex.quote(str(clone))} && git rev-parse HEAD && "
        f"{{ git cat-file -e {other} 2>/dev/null && echo fetched-other || echo skipped-other; }}"
    )
    assert result.output.split() == [head, "skipped-other"]


async def test_public_checkout_produces_diff_from_pinned_pull_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = _ShellBackend()
    source, work_dir = tmp_path / "source", tmp_path / "work"
    commit = "git -c user.name=Test -c user.email=test@example.com commit -q -m"
    setup = await shell.aexecute(
        f"git init -q -b main {shlex.quote(str(source))} && cd {shlex.quote(str(source))} && "
        f"echo base > file.txt && git add file.txt && {commit} base && git rev-parse HEAD && "
        f"git checkout -q --detach && echo head > file.txt && {commit} head -a && "
        "git update-ref refs/pull/7/head HEAD && git rev-parse HEAD"
    )
    assert setup.exit_code == 0, setup.output
    base, head = setup.output.split()
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{source.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/acme/widget.git")

    backend = cast(SandboxBackendProtocol, shell)
    await prepare_review_repo_or_raise(
        backend,
        work_dir=str(work_dir),
        repo_owner="acme",
        repo_name="widget",
        head_sha=head,
        pr_number=7,
        base_sha=base,
        public_https=True,
    )
    assert (work_dir / "widget" / "file.txt").read_text() == "head\n"
    diff = await compute_diff_in_sandbox(
        backend, str(work_dir / "widget"), base, head, merge_base=True
    )
    assert "-base\n+head\n" in diff


async def test_unfetchable_head_fails_with_the_fetch_error(tmp_path: Path) -> None:
    shell = _ShellBackend()
    source, clone = tmp_path / "source", tmp_path / "work" / "widget"
    commit = "git -c user.name=Test -c user.email=test@example.com commit -q --allow-empty -m"
    setup = await shell.aexecute(
        f"git init -q -b main {shlex.quote(str(source))} && cd {shlex.quote(str(source))} && "
        f"{commit} base && git rev-parse HEAD && "
        f"git clone -q . {shlex.quote(str(clone))} && "
        f"{commit} head && git rev-parse HEAD && "
        f"git -C {shlex.quote(str(clone))} remote set-url origin {tmp_path / 'missing'}"
    )
    assert setup.exit_code == 0, setup.output
    base, head = setup.output.split()

    with pytest.raises(ReviewRepoPreparationError) as error:
        await prepare_review_repo_or_raise(
            cast(SandboxBackendProtocol, shell),
            work_dir=str(tmp_path / "work"),
            repo_owner="acme",
            repo_name="widget",
            head_sha=head,
            pr_number=7,
            base_sha=base,
        )
    assert f"{tmp_path / 'missing'}" in str(error.value)
    assert f"Could not fetch the pull request head {head} from origin" in str(error.value)
    assert "unable to read tree" not in str(error.value)


@pytest.mark.parametrize("fetchable", [True, False])
async def test_recovered_checkout_fetches_previous_commit_or_reviews_full_diff(
    tmp_path: Path, fetchable: bool
) -> None:
    shell = _ShellBackend()
    source, checkout = tmp_path / "source", tmp_path / "checkout"
    commit = "git -c user.name=Test -c user.email=test@example.com commit -qam"
    setup = await shell.aexecute(
        f"git init -qb main {shlex.quote(str(source))} && cd {shlex.quote(str(source))} && "
        f"printf 'base\\n' > app.py && git add app.py && {commit} base && git rev-parse HEAD && "
        f"printf 'previous\\n' > app.py && {commit} previous && git rev-parse HEAD && "
        f"git reset -q --hard HEAD~ && printf 'current\\n' > app.py && {commit} current && "
        f"git rev-parse HEAD && git clone -q --no-local --single-branch "
        f"{shlex.quote(str(source))} {shlex.quote(str(checkout))}"
    )
    assert setup.exit_code == 0, setup.output
    base, previous, head = setup.output.splitlines()
    missing = await shell.aexecute(f"git -C {shlex.quote(str(checkout))} cat-file -e {previous}")
    assert missing.exit_code != 0
    if not fetchable:
        changed = await shell.aexecute(
            f"git -C {shlex.quote(str(checkout))} remote set-url origin {tmp_path / 'missing'}"
        )
        assert changed.exit_code == 0, changed.output
    backend = MagicMock(
        aexecute=shell.aexecute,
        adownload_files=AsyncMock(return_value=[]),
        aupload_files=AsyncMock(return_value=[]),
    )
    diff = await materialize_review_diff(
        backend,
        work_dir=str(checkout),
        base_ref=previous,
        head_ref=head,
        merge_base=False,
        fallback_base_ref=base,
    )
    assert diff.merge_base is not fetchable
    assert diff.base_ref == (previous if fetchable else base)
    assert "-previous" in diff.diff_text if fetchable else "-base" in diff.diff_text
    assert "+current" in diff.diff_text
    assert backend.aupload_files.await_args.args[0] == [(diff.path, diff.diff_text.encode())]


@pytest.mark.parametrize("mode", ["rebase", "merge"])
async def test_rebased_or_merged_re_review_falls_back_to_pr_diff(tmp_path: Path, mode: str) -> None:
    shell = _ShellBackend()
    repo = tmp_path / "repo"
    git = "git -c user.name=Test -c user.email=test@example.com"
    commit = f"{git} commit -qam"
    update = f"{git} rebase -q main" if mode == "rebase" else f"{git} merge -q --no-edit main"
    setup = await shell.aexecute(
        f"git init -qb main {shlex.quote(str(repo))} && cd {shlex.quote(str(repo))} && "
        f"printf 'v0\\n' > app.py && git add app.py && {commit} init && "
        f"git checkout -qb feat && printf 'v1\\n' > app.py && {commit} pr1 && git rev-parse HEAD && "
        f"git checkout -q main && printf 'base\\n' > base_only.py && git add base_only.py && "
        f"{commit} base_update && git rev-parse HEAD && "
        f"git checkout -q feat && {update} && printf 'v2\\n' > app.py && {commit} pr2 && git rev-parse HEAD"
    )
    assert setup.exit_code == 0, setup.output
    previous, new_base, head = setup.output.splitlines()
    backend = MagicMock(
        aexecute=shell.aexecute,
        adownload_files=AsyncMock(return_value=[]),
        aupload_files=AsyncMock(return_value=[]),
    )
    diff = await materialize_review_diff(
        backend,
        work_dir=str(repo),
        base_ref=previous,
        head_ref=head,
        merge_base=False,
        fallback_base_ref=new_base,
    )
    assert diff.merge_base is True
    assert diff.base_ref == new_base
    assert "base_only.py" not in diff.diff_text
    assert "+v2" in diff.diff_text
