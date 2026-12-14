"""Read-only git for walkthroughs: a PR's diff and lines, through refs pinned in a sandbox checkout.

Refs under ``refs/walkthrough/`` pin the head and merge base a walkthrough is at.
The sandbox may be shared with the thread that is changing the code, so
everything is read through those refs and the working tree is never touched.
Work on the diff's lines runs in the sandbox (``openswe/sandbox_scripts/walkthrough.py``),
so only an index of hunks and the rendered chunks come back.
"""

import re
import secrets
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Self

import httpx2
from deepagents.backends.protocol import ExecuteResponse, SandboxBackendProtocol
from pydantic import BaseModel, JsonValue, ValidationError

from openswe.github.http import GitHubAppUnavailable, GitHubError
from openswe.github.pull_request_status import PullRequestClient
from openswe.sandboxes.paths import (
    WORKSPACE_DIR,
    CheckoutSearch,
    declared_work_dir,
    remember_work_dir,
    resolve_checkout_dir,
    resolve_sandbox_work_dir,
)
from openswe.sandboxes.repo_prep import BLOBLESS_CLONE_ARGS
from openswe.sandboxes.scripts import SandboxScript, SandboxScriptError
from openswe.walkthrough.diff import Carry, DiffIndex, LineMaps
from openswe.walkthrough.lines import LinePoint, LineSet, Sign

GIT_TIMEOUT_SECONDS = 300
HEAD_REF = "refs/walkthrough/head"
MERGE_BASE_REF = "refs/walkthrough/merge-base"
_DIFF = "git -c core.quotePath=false diff --no-color --no-ext-diff --no-renames --full-index"
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class CheckoutError(RuntimeError):
    """A git step in the walkthrough checkout failed."""


class CheckoutRateLimited(CheckoutError):
    """GitHub refused the checkout's lookups for a rate limit; it takes them again at ``retry_at``."""

    def __init__(self, error: GitHubError) -> None:
        self.retry_at = error.resume_at
        super().__init__(
            f"GitHub is rate-limiting Robin ({error.failure_reason}); "
            f"trying again after {self.retry_at:%H:%M} UTC"
        )


class ReadFile(BaseModel):
    """A file to read: its heading, and each hunk's first changed line, heading and whether
    to show it."""

    path: str
    heading: str
    marks: list[tuple[Sign, int, str, bool]]


class _ReadPage(BaseModel):
    text: str
    # ``(path, sign, lineno)`` of the changed line the next page starts at.
    next: tuple[str, Sign, int] | None = None


@dataclass(frozen=True)
class PinnedCheckout:
    backend: SandboxBackendProtocol
    repo_dir: str
    revisions: tuple[str, str] = (MERGE_BASE_REF, HEAD_REF)

    def at(self, revisions: tuple[str, str]) -> Self:
        return replace(self, revisions=revisions)

    @classmethod
    async def locate(cls, backend: SandboxBackendProtocol, repo: str) -> Self:
        checkout, _ = await cls._locate(backend, repo, read_pins=False)
        return checkout

    @classmethod
    async def locate_pinned(
        cls, backend: SandboxBackendProtocol, repo: str
    ) -> tuple[Self, ExecuteResponse | None]:
        """``locate``, also reading the refs ``pinned`` reads, in one command.

        Returns the answer to hand ``pinned`` as ``probed``, or ``None`` when the
        command could not settle where the checkout is and ``pinned`` must ask again.
        Every sandbox command opens its own connection, which costs more than these checks.
        """
        return await cls._locate(backend, repo, read_pins=True)

    @classmethod
    async def _locate(
        cls, backend: SandboxBackendProtocol, repo: str, *, read_pins: bool
    ) -> tuple[Self, ExecuteResponse | None]:
        cls._check_name(repo)
        work_dir = declared_work_dir(backend) or WORKSPACE_DIR
        search = CheckoutSearch(work_dir, repo)
        quoted_work_dir = shlex.quote(work_dir)
        # Fresh each call, so nothing a checkout or the sandbox prints can pass for it.
        located = f"open-swe-checkout-located-{secrets.token_hex(16)}"
        command = (
            f"test -d {quoted_work_dir} && test -w {quoted_work_dir} || exit 0\n"
            f"found=$({search.command})\n"
            "found_status=$?\n"
            f'printf "%s:%s{located}" "$found_status" "$found"\n'
        )
        if read_pins:
            command += (
                f'if [ "$found_status" -eq 0 ] && [ -n "$found" ]; then dir=$found; '
                f"else dir={shlex.quote(search.repo_dir)}; fi\n" + cls._pinned_command('"$dir"')
            )
        result = await backend.aexecute(command, timeout=GIT_TIMEOUT_SECONDS)
        found, marked, refs = result.output.partition(located)
        if not marked:
            # An unwritable work dir, or a command cut short: search as ``locate`` does.
            work_dir = await resolve_sandbox_work_dir(backend)
            return cls(backend, await resolve_checkout_dir(backend, work_dir, repo)), None
        remember_work_dir(backend, work_dir)
        status, _, shell_dir = found.partition(":")
        exit_code = int(status) if status.isdigit() else None
        repo_dir = search.found(shell_dir, exit_code)
        checkout = cls(backend, repo_dir)
        if not read_pins:
            return checkout, None
        # The refs were read in the directory the shell picked; trust them only if it is this one.
        if repo_dir != (shell_dir if exit_code == 0 and shell_dir else search.repo_dir):
            return checkout, None
        return checkout, ExecuteResponse(
            output=refs, exit_code=result.exit_code, truncated=result.truncated
        )

    @staticmethod
    def _check_name(repo: str) -> None:
        if not _REPO_NAME_RE.fullmatch(repo):
            raise CheckoutError("walkthrough repository name is invalid")

    @staticmethod
    def _pinned_command(repo_dir: str) -> str:
        """Prints the pinned merge base and head of the checkout at ``repo_dir``, a shell word."""
        return (
            f"cd {repo_dir} 2>/dev/null && "
            f"test -e .git || exit 72\n"
            f"git rev-parse -q --verify {MERGE_BASE_REF} && git rev-parse -q --verify {HEAD_REF}"
        )

    async def _run(self, script: str, *, cwd: str = "", setup: str = "") -> str:
        """Run ``script`` in ``cwd``, stopping at its first failure; ``setup`` runs first, unchecked."""
        result = await self.backend.aexecute(
            f"{setup}set -e\ncd {shlex.quote(cwd or self.repo_dir)}\n{script}",
            timeout=GIT_TIMEOUT_SECONDS,
        )
        if result.exit_code not in (0, None):
            raise CheckoutError(result.output.strip()[-2000:])
        return result.output

    async def pinned(
        self, *, allow_missing: bool = False, probed: ExecuteResponse | None = None
    ) -> tuple[str, str] | None:
        """The ``(merge base, head)`` this checkout is pinned to, or ``None`` when there is none.

        ``probed`` is the answer ``locate_pinned`` already read, so none is asked for again.
        """
        result = probed
        if result is None:
            result = await self.backend.aexecute(
                self._pinned_command(shlex.quote(self.repo_dir)), timeout=GIT_TIMEOUT_SECONDS
            )
        if result.exit_code == 72:
            if allow_missing:
                return None
            raise CheckoutError(
                f"Repository not found at {self.repo_dir}; restore or prepare the repository "
                "checkout in this sandbox before opening the walkthrough."
            )
        lines = result.output.split()
        if result.exit_code not in (0, None) or len(lines) != 2:
            return None
        return lines[0], lines[1]

    async def pin(
        self, *, full_name: str, pr_number: int, head_sha: str, against: str | None = None
    ) -> bool:
        """Fetch and pin the PR's head and its merge base, cloning the repository if it is missing.

        The merge base is GitHub's, against the base branch as it is now, so a
        stale ``base.sha`` cannot pull the base branch's own commits into the diff.
        Returns whether anything changed; a checkout already pinned there is left alone.
        """
        owner, _, repo = full_name.partition("/")
        try:
            async with PullRequestClient.as_app(owner, repo, pr_number) as pull:
                merge_base_sha = await pull.merge_base(head_sha, against=against)
        except httpx2.HTTPStatusError as exc:
            error = exc if isinstance(exc, GitHubError) else GitHubError(exc.response)
            if error.rate_limited:
                raise CheckoutRateLimited(error) from exc
            raise CheckoutError(f"could not find the pull request's merge base: {exc}") from exc
        except (GitHubAppUnavailable, httpx2.HTTPError, ValueError) as exc:
            raise CheckoutError(f"could not find the pull request's merge base: {exc}") from exc
        work_dir, _, name = self.repo_dir.rpartition("/")
        merge_base, head = shlex.quote(merge_base_sha), shlex.quote(head_sha)
        pull_ref = shlex.quote(f"refs/pull/{pr_number}/head")
        # Fresh each call, so nothing a checkout or the sandbox prints can pass for it.
        already = f"open-swe-already-pinned-{secrets.token_hex(16)}"
        # One command, as each opens its own connection: a checkout already pinned here
        # stops before the work dir is made, and the clone and fetches never run.
        setup = (
            f"if ( cd {shlex.quote(self.repo_dir)} 2>/dev/null && test -e .git"
            f' && [ "$(git rev-parse -q --verify {MERGE_BASE_REF} 2>/dev/null)" = {merge_base} ]'
            f' && [ "$(git rev-parse -q --verify {HEAD_REF} 2>/dev/null)" = {head} ] ); then\n'
            f"  printf %s {already}\n"
            "  exit 0\n"
            "fi\n"
            f"mkdir -p {shlex.quote(work_dir)} >/dev/null 2>&1 || true\n"
        )
        output = await self._run(
            f"[ -d {shlex.quote(name)}/.git ] || gh repo clone {shlex.quote(full_name)} "
            f"{shlex.quote(name)} -- --quiet {BLOBLESS_CLONE_ARGS}\n"
            f"cd {shlex.quote(name)}\n"
            # The scout's repo prep has usually fetched both already; each fetch is a GitHub round trip.
            f"for sha in {head} {merge_base}; do\n"
            '  git cat-file -e "$sha^{commit}" 2>/dev/null'
            ' || git fetch --quiet origin "$sha" 2>/dev/null || true\n'
            "done\n"
            f"git cat-file -e {head}^{{commit}} 2>/dev/null"
            f" || git fetch --quiet origin {pull_ref} 2>/dev/null || true\n"
            f"git cat-file -e {merge_base}^{{commit}}\n"
            f"git cat-file -e {head}^{{commit}}\n"
            f"git update-ref {MERGE_BASE_REF} {merge_base}\n"
            f"git update-ref {HEAD_REF} {head}",
            cwd=work_dir,
            setup=setup,
        )
        return already not in output

    async def diff(self) -> str:
        """The PR's diff from its merge base, with git's default context."""
        return await self._run(f"{_DIFF} {shlex.join(self.revisions)}")

    @cached_property
    def _script(self) -> SandboxScript:
        return SandboxScript(
            "walkthrough.py",
            f"{self.repo_dir.rpartition('/')[0]}/.open-swe/scripts",
            reads_request_files=True,
        )

    async def _ask(self, request: dict[str, JsonValue]) -> dict[str, JsonValue]:
        try:
            return await self._script.run(
                self.backend,
                {"repo": self.repo_dir, "revisions": list(self.revisions), **request},
                timeout=GIT_TIMEOUT_SECONDS,
            )
        except (SandboxScriptError, RuntimeError) as exc:
            raise CheckoutError(str(exc)) from exc

    async def index(self) -> DiffIndex:
        """The PR's changed files and their hunks, from its merge base to its head."""
        return DiffIndex.model_validate(await self._ask({"op": "index"}))

    async def carry(self, head_sha: str, merge_base_sha: str, into: DiffIndex) -> Carry | None:
        """How lines moved since ``head_sha``; ``None`` when that commit can no longer be read."""
        found = await self._ask(
            {"op": "maps", "old_head": head_sha, "old_merge_base": merge_base_sha}
        )
        if "missing" in found:
            return None
        return Carry(LineMaps.model_validate(found), into)

    async def render(self, lines: LineSet) -> str:
        """``lines`` as a reader sees a chunk: its own lines only, at real line numbers."""
        return (await self.render_chunks([lines]))[0]

    async def render_chunks(self, chunks: Sequence[LineSet]) -> list[str]:
        """Each chunk's lines rendered as by ``render``, in one sandbox round trip."""
        if not chunks:
            return []
        found = await self._ask({"op": "render", "sets": [lines.dump() for lines in chunks]})
        codes = found.get("codes")
        if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
            raise CheckoutError("the sandbox rendered no chunks")
        return [str(code) for code in codes]

    async def read(
        self, files: list[ReadFile], *, start: LinePoint | None, budget: int
    ) -> tuple[str, LinePoint | None]:
        """``files``' diffs with each changed line named, up to about ``budget`` characters,
        and the changed line to resume at when more follows."""
        found = await self._ask(
            {
                "op": "read",
                "files": [file.model_dump() for file in files],
                "start": [start.path, start.sign, start.lineno] if start else None,
                "budget": budget,
            }
        )
        try:
            page = _ReadPage.model_validate(found)
        except ValidationError as exc:
            raise CheckoutError("the sandbox read no diff") from exc
        if page.next is None:
            return page.text, None
        path, sign, lineno = page.next
        return page.text, LinePoint(path=path, sign=sign, lineno=lineno)

    async def wordless(self, sets: Sequence[LineSet]) -> list[bool]:
        """Which of ``sets`` hold only braces, punctuation or blank lines."""
        if not sets:
            return []
        found = await self._ask({"op": "wordless", "sets": [lines.dump() for lines in sets]})
        flags = found.get("wordless")
        if not isinstance(flags, list) or not all(isinstance(flag, bool) for flag in flags):
            raise CheckoutError("the sandbox checked no lines")
        return [flag is True for flag in flags]
