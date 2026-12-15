"""Deterministic repo prep for the reviewer sandbox.

The reviewer reviews a single PR, so we clone its repo and check out the PR
head during agent init -- before the first model call -- instead of asking the
LLM to narrate ``gh repo clone`` mid-run. Pre-cloning also lets ``SkillsMiddleware``
discover the repo's ``.agents/skills`` / ``.claude/skills`` at its one-shot
``before_agent`` scan.

Best-effort: any failure leaves the sandbox usable (the review still works off
the fetched diff) and returns ``False`` so callers can skip skill wiring.
"""

import asyncio
import base64
import hashlib
import json
import logging
import posixpath
import re
import shlex
from collections.abc import Sequence
from datetime import timedelta

from deepagents.backends.protocol import FileDownloadResponse, SandboxBackendProtocol
from pydantic import TypeAdapter

from openswe.sandboxes.read_only_backend import ReadOnlyBackend

logger = logging.getLogger(__name__)

CLONE_TIMEOUT_SECONDS = 240
PREP_LOCK_TIMEOUT_SECONDS = 120

DEFAULT_SKILL_DIRS = (".agents/skills", ".claude/skills")

TRUSTED_SKILLS_DIRNAME = ".review-skills"

# A review reads the PR's trees, not its history's contents: a blobless clone
# downloads commits and trees only and fetches blobs as checkout, diff or show
# first touch them, which cuts a large repo's clone several-fold.
BLOBLESS_CLONE_ARGS = "--filter=blob:none"


def _fetch_missing(shas: Sequence[str]) -> list[str]:
    """Shell lines fetching whichever of ``shas`` the clone lacks, and nothing else.

    Execution images preload a full clone, and refreshing all of its branches
    (langchainplus has over 12,000) took minutes; a reused sandbox usually has
    every commit already and fetches nothing.
    """
    return [
        "missing=",
        f"for sha in {' '.join(shlex.quote(sha) for sha in shas)}; do",
        '  git cat-file -e "$sha^{commit}" 2>/dev/null || missing="$missing $sha"',
        "done",
        # One round trip for all of them, then one each if a commit is unreachable.
        # Fetch errors stay in the output: when a commit is still missing below, they say why.
        'if [ -n "$missing" ] && ! git fetch --quiet --no-tags origin $missing; then',
        '  for sha in $missing; do git fetch --quiet --no-tags origin "$sha" || true; done',
        "fi",
    ]


def _prep_command(
    work_dir: str,
    repo_owner: str,
    repo_name: str,
    head_sha: str,
    pr_number: int | None,
    base_sha: str,
    public_https: bool,
) -> str:
    repo_dir = posixpath.join(work_dir, repo_name)
    q_work_dir = shlex.quote(work_dir)
    q_repo_dir = shlex.quote(repo_dir)
    q_full_name = shlex.quote(f"{repo_owner}/{repo_name}")
    q_repo_name = shlex.quote(repo_name)
    q_head = shlex.quote(head_sha) if head_sha else ""
    clone_args = f"{BLOBLESS_CLONE_ARGS} --no-checkout" if q_head else BLOBLESS_CLONE_ARGS
    clone = f"gh repo clone {q_full_name} -- {clone_args}"
    if public_https:
        clone_url = shlex.quote(f"https://github.com/{repo_owner}/{repo_name}.git")
        clone = f"git clone {clone_args} -- {clone_url} {q_repo_name}"

    lines = [
        "set -e",
        *(["export GIT_TERMINAL_PROMPT=0"] if public_https else []),
        f"mkdir -p {q_work_dir}",
        f"exec 9>{shlex.quote(repo_dir + '.review-prep.lock')}",
        f'flock -w {PREP_LOCK_TIMEOUT_SECONDS} 9 || {{ echo "Timed out waiting for review repository preparation lock" >&2; exit 1; }}',
        f"if [ -d {q_repo_dir}/.git ]; then",
        f"  cd {q_repo_dir}",
        "  git_process_status=0",
        "  pgrep -x git >/dev/null || git_process_status=$?",
        '  if [ "$git_process_status" -eq 1 ]; then',
        "    rm -f .git/index.lock .git/shallow.lock",
        "  fi",
        "else",
        # The head checkout below replaces the default branch's, so skip fetching its blobs.
        f"  cd {q_work_dir} && {clone} && cd {q_repo_name}",
        "fi",
    ]
    shas = [sha for sha in (base_sha, head_sha) if sha]
    if shas:
        lines.extend(_fetch_missing(shas))
    if q_head:
        if pr_number is not None:
            # The pull ref covers fork PRs whose head is not reachable from origin's branches.
            pull_ref = shlex.quote(f"refs/pull/{pr_number}/head")
            lines.append(
                f"git cat-file -e {q_head}^{{commit}} 2>/dev/null"
                f" || git fetch --quiet --no-tags origin {pull_ref} || true"
            )
        # Without this, checking out a commit the fetches could not get dies with git's
        # misleading "unable to read tree".
        lines.append(
            f"git cat-file -e {q_head}^{{commit}} 2>/dev/null"
            f' || {{ echo "Could not fetch the pull request head "{q_head}" from origin" >&2; exit 1; }}'
        )
        # --force: a reused sandbox can have a dirty worktree from a previous
        # run, which would otherwise block the checkout and silently leave the
        # tree at the old head. Strict on purpose: a failed checkout must fail
        # the prep so callers know the tree is NOT at the PR head.
        lines.append(f"git checkout --force {q_head} --quiet")
        lines.append(f'[ "$(git rev-parse HEAD)" = {q_head} ]')
    return "\n".join(lines)


class ReviewRepoPreparationError(RuntimeError):
    """Repository preparation failed with bounded sandbox diagnostics."""

    def __init__(self, output: str) -> None:
        super().__init__(output.strip()[-2000:])


async def prepare_review_repo(
    sandbox_backend: SandboxBackendProtocol,
    *,
    work_dir: str,
    repo_owner: str,
    repo_name: str,
    head_sha: str,
    pr_number: int | None = None,
    base_sha: str = "",
    public_https: bool = False,
) -> bool:
    """Best-effort preparation; return whether the repo is at the requested head."""
    try:
        await prepare_review_repo_or_raise(
            sandbox_backend,
            work_dir=work_dir,
            repo_owner=repo_owner,
            repo_name=repo_name,
            head_sha=head_sha,
            pr_number=pr_number,
            base_sha=base_sha,
            public_https=public_https,
        )
    except ReviewRepoPreparationError:
        logger.warning(
            "Failed to prep review repo",
            extra={"repo_owner": repo_owner, "repo_name": repo_name},
            exc_info=True,
        )
        return False
    return True


async def prepare_review_repo_or_raise(
    sandbox_backend: SandboxBackendProtocol,
    *,
    work_dir: str,
    repo_owner: str,
    repo_name: str,
    head_sha: str,
    pr_number: int | None = None,
    base_sha: str = "",
    public_https: bool = False,
) -> None:
    """Prepare the repository or raise with the available failure output."""
    if not repo_owner or not repo_name:
        raise ReviewRepoPreparationError("Missing repository owner or name")
    if public_https and not (
        re.fullmatch(r"[A-Za-z0-9-]+", repo_owner)
        and re.fullmatch(r"[A-Za-z0-9_.-]+", repo_name)
        and repo_name not in {".", ".."}
    ):
        raise ReviewRepoPreparationError("Invalid public GitHub repository name")
    command = _prep_command(
        work_dir, repo_owner, repo_name, head_sha, pr_number, base_sha, public_https
    )
    try:
        result = await sandbox_backend.aexecute(
            command, timeout=CLONE_TIMEOUT_SECONDS + PREP_LOCK_TIMEOUT_SECONDS
        )
    except Exception as exc:
        raise ReviewRepoPreparationError(str(exc)) from exc
    if result.exit_code not in (0, None):
        raise ReviewRepoPreparationError(result.output or f"Preparation exited {result.exit_code}")
    logger.info(
        "Prepped review repo",
        extra={"repo_owner": repo_owner, "repo_name": repo_name, "head_sha": head_sha},
    )


async def materialize_trusted_skills(
    sandbox_backend: SandboxBackendProtocol,
    *,
    repo_dir: str,
    trusted_ref: str,
    skill_dirs: Sequence[str] = DEFAULT_SKILL_DIRS,
) -> tuple[list[str], bool]:
    """Extract skills from the pinned base SHA and report any extraction failure."""
    if not trusted_ref:
        return [], False
    dest_root = posixpath.join(posixpath.dirname(repo_dir), TRUSTED_SKILLS_DIRNAME)
    q_ref = shlex.quote(trusted_ref)
    dests = {skill_dir: posixpath.join(dest_root, skill_dir) for skill_dir in skill_dirs}
    extractions = [
        f"if ! entry=$(git ls-tree {q_ref} -- {shlex.quote(skill_dir)}); then failed=1; "
        'elif [ -n "$entry" ]; then '
        f"(rm -rf {shlex.quote(dest)} && mkdir -p {shlex.quote(dest)} && "
        f"git archive {q_ref} {shlex.quote(skill_dir)} | "
        f"tar -x --strip-components={len(skill_dir.split('/'))} -C {shlex.quote(dest)} && "
        f"echo {shlex.quote(dest)}) || failed=1; fi"
        for skill_dir, dest in dests.items()
    ]
    command = "\n".join(
        [
            "set -o pipefail",
            f"cd {shlex.quote(repo_dir)} || exit 1",
            "failed=0",
            *extractions,
            'exit "$failed"',
        ]
    )
    result = await sandbox_backend.aexecute(f"bash -c {shlex.quote(command)}")
    extracted = set(result.output.splitlines())
    return [f"{dest}/" for dest in dests.values() if dest in extracted], (
        result.truncated or result.exit_code != 0
    )


_SKILL_BATCH_LIMIT = 1_048_576
_SKILL_BATCH_TOO_LARGE = 75
_SKILL_BATCH_RESPONSE = TypeAdapter(list[str | None])
_SKILL_BATCH_SCRIPT = """
import base64, json, sys
from pathlib import Path

limit, too_large = map(int, sys.argv[1:3])
remaining = limit * 3 // 4
files = []
for name in sys.argv[3:]:
    requested = Path(name)
    root = requested.parents[1].resolve()
    path = requested.resolve()
    if not path.is_relative_to(root) or not path.is_file():
        files.append(None)
        continue
    with path.open('rb') as file:
        data = file.read(remaining + 1)
    remaining -= len(data)
    if remaining < 0:
        sys.exit(too_large)
    files.append(base64.b64encode(data).decode('ascii'))
output = json.dumps(files)
if len(output) > limit:
    sys.exit(too_large)
print(output)
"""


class TrustedSkillFiles(ReadOnlyBackend):
    """Batch the reviewer's catalog reads without changing the shared backend."""

    def __init__(
        self, sandbox: SandboxBackendProtocol, sources: list[str], repo_dir: str, trusted_ref: str
    ) -> None:
        super().__init__(sandbox)
        self._sandbox = sandbox
        self._roots = {path.rstrip("/") for path in sources}
        self._cache_key = None
        if isinstance(sandbox.id, str) and sandbox.id:
            key = json.dumps([sandbox.id, repo_dir, trusted_ref, sources]).encode()
            self._cache_key = f"openswe:trusted-skill-prompt:v2:{hashlib.sha256(key).hexdigest()}"

    async def cached_prompt(self) -> str | None:
        if self._cache_key is None:
            return None
        try:
            from langgraph_api.cache import cache_get

            async with asyncio.timeout(0.5):
                cached = await cache_get(self._cache_key)
        except Exception:
            logger.warning("Could not read the trusted skill catalog cache", exc_info=True)
            return None
        return cached if isinstance(cached, str) else None

    async def remember_prompt(self, prompt: str) -> None:
        if self._cache_key is None:
            return
        try:
            from langgraph_api.cache import cache_set

            async with asyncio.timeout(0.5):
                await cache_set(self._cache_key, prompt, timedelta(hours=1))
        except Exception:
            logger.warning("Could not keep the trusted skill catalog", exc_info=True)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        if any(
            posixpath.normpath(path) != path
            or posixpath.basename(path) != "SKILL.md"
            or posixpath.dirname(posixpath.dirname(path)) not in self._roots
            for path in paths
        ):
            raise ValueError("Skill batch requested a file outside the trusted sources")
        result = await self._sandbox.aexecute(
            shlex.join(
                [
                    "python3",
                    "-I",
                    "-c",
                    _SKILL_BATCH_SCRIPT,
                    str(_SKILL_BATCH_LIMIT),
                    str(_SKILL_BATCH_TOO_LARGE),
                    *paths,
                ]
            )
        )
        if result.exit_code == _SKILL_BATCH_TOO_LARGE and len(paths) > 1:
            mid = len(paths) // 2
            return await self.adownload_files(paths[:mid]) + await self.adownload_files(paths[mid:])
        if result.exit_code != 0 or result.truncated or len(result.output) > _SKILL_BATCH_LIMIT + 1:
            raise ReviewRepoPreparationError(
                "Could not collect the trusted skill files in one batch"
            )
        contents = _SKILL_BATCH_RESPONSE.validate_json(result.output)
        return [
            FileDownloadResponse(path=path, content=base64.b64decode(content, validate=True))
            if content is not None
            else FileDownloadResponse(path=path, content=None, error="file_not_found")
            for path, content in zip(paths, contents, strict=True)
        ]
