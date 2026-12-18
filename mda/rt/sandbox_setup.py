"""Ready the thread's sandbox for the run's git work: its work dir, its git identity and,
in a sandbox the run creates, a current checkout of the thread's repository.

MDA runs no hook of the project's as it creates or adopts a sandbox, so each run readies
the sandbox MDA opened for it, in the background as the run starts, with one command that
leaves a readied sandbox as it was. The run asks for a new sandbox without waiting for it to
boot, so readying it first waits for the boot. A call that needs the sandbox waits for the
boot (``booted``), and a tool that may change a checkout for the readying (``done``),
both in ``rt.file_tools``; the turn's git baseline (``rt.git_evidence``) waits for the
readying too without retrying a failed boot, since it runs in the background, whereas the
first tool call that needs the sandbox retries a cached boot failure once so a sandbox
that recovered after run start is not ended by a stale error.

A sandbox boots from an image whose checkouts may be hours old, so as MDA creates one the
readying also fetches the repositories the catalog names (``SandboxSpec.refresh_checkouts``)
and fast-forwards each checkout that is clean and on its default branch, leaving any other
as it is, and never replaces a file the checkout ignores. Its status read
(``REFRESH_STATUS_SECONDS``) and fetch (``REFRESH_FETCH_SECONDS``) are each bounded, and one
that fails or times out only leaves its checkout as the image had it; the whole refresh leaves
a fast-forward it starts time to finish. What it did goes on the turn's trace
(``robin_checkout_refresh``) and, once, to the agent (``refresh_report``). Every sandbox call
waits for an in-progress refresh, so no call reads a checkout that is about to move.
"""

import asyncio
import logging
import posixpath
import shlex
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Final, Protocol

from deepagents.backends.protocol import SandboxBackendProtocol
from managed_deepagents import RunEndingError
from pydantic import JsonValue
from runtime_api.sandbox_setup import WORK_DIR, GitIdentity

from rt.backend import Run, RunLocal

logger = logging.getLogger(__name__)

# How long reading one checkout's status may take before it is left as it was. The read stats
# every tracked file, which in a sandbox booted alongside many others can take well past the
# fetch's bound; once read, the index it writes makes the fast-forward's own check quick.
REFRESH_STATUS_SECONDS: Final = 45
# How long fetching one checkout's default branch may take before it is left as it was.
REFRESH_FETCH_SECONDS: Final = 15
# What the whole refresh allows a fast-forward past those bounds, so a merge it starts finishes.
REFRESH_MERGE_SECONDS: Final = 30
# Fast-forwards the checkout in "$1" from "$2" (``owner/name``, lowercase) when it has no
# uncommitted changes to tracked files, is on origin's default branch, and origin is that
# repository; prints one line saying what it did. Untracked files are not read: the
# fast-forward refuses to replace one, as it refuses an ignored one. A bounded step that runs
# out of time says so (``timeout`` exits 124).
_REFRESH: Final = r"""refresh() (
  repo="$2"
  cd "$1" 2>/dev/null && [ -d .git ] || { echo "$repo: skipped, no checkout"; exit 0; }
  origin=$(git config --get remote.origin.url | tr '[:upper:]' '[:lower:]')
  origin=${origin%/}; origin=${origin%.git}
  case "$origin" in
    "https://github.com/$repo" | "git@github.com:$repo" | "ssh://git@github.com/$repo") ;;
    *) echo "$repo: skipped, origin is another repository"; exit 0 ;;
  esac
  default=$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD) \
    || { echo "$repo: skipped, no default branch"; exit 0; }
  branch=${default#origin/}
  [ "$(git symbolic-ref --quiet --short HEAD)" = "$branch" ] \
    || { echo "$repo: skipped, not on $branch"; exit 0; }
  status=$($status_bound git status --porcelain --untracked-files=no) \
    || { [ $? = 124 ] && echo "$repo: skipped, status timed out" || echo "$repo: skipped, status failed"; exit 0; }
  [ -z "$status" ] || { echo "$repo: skipped, uncommitted changes"; exit 0; }
  before=$(git rev-parse --short HEAD)
  GIT_TERMINAL_PROMPT=0 $bounded git fetch --quiet --no-tags origin \
    "+refs/heads/$branch:refs/remotes/origin/$branch" 2>&1 \
    || { [ $? = 124 ] && echo "$repo: skipped, fetch timed out" || echo "$repo: skipped, fetch failed"; exit 0; }
  git -c core.hooksPath=/dev/null merge --ff-only --no-overwrite-ignore --quiet \
    "refs/remotes/origin/$branch" >/dev/null 2>&1 || { echo "$repo: skipped, cannot fast-forward $branch"; exit 0; }
  echo "$repo: $branch at $(git rev-parse --short HEAD), was $before"
)"""


class Boot(Protocol):
    """Why a sandbox could not boot, or None once it has."""

    @property
    def error(self) -> str | None: ...


class SandboxUnavailableError(RunEndingError):
    """The thread's sandbox could not boot; its message is why. It ends the run, once the
    person has been told."""


class SandboxSetup:
    """One run's readying of its sandbox; each run has its own (``sandbox_setup``)."""

    def __init__(self) -> None:
        self._boot: Callable[[], Awaitable[Boot]] | None = None
        self._booted: asyncio.Future[Boot] | None = None
        self._boot_retried = False
        self._ready: asyncio.Task[None] | None = None
        self._setup_args: (
            tuple[
                SandboxBackendProtocol,
                GitIdentity,
                Sequence[str],
                Callable[[Mapping[str, JsonValue]], None] | None,
            ]
            | None
        ) = None
        self._setup_boot_failed = False
        self._refreshes = False
        self._report: list[str] | None = None

    @staticmethod
    def command(identity: GitIdentity) -> str:
        """Try to ready the work dir, and require writing ``identity``."""
        work_dir = shlex.quote(WORK_DIR)
        return (
            f"mkdir -p {work_dir} && test -w {work_dir} || "
            f"echo Cannot prepare sandbox work directory {work_dir} >&2; "
            f"git config --global user.name {shlex.quote(identity.name)} && "
            f"git config --global user.email {shlex.quote(identity.email)}"
        )

    @staticmethod
    def refresh_command(repos: Sequence[str], work_dir: str = WORK_DIR) -> str:
        """Fetch each of ``repos`` (``owner/name``) into its checkout under ``work_dir`` and
        fast-forward the checkout where that is safe; prints a line per repository."""
        calls = [
            f"refresh {shlex.quote(posixpath.join(work_dir, repo.rsplit('/', 1)[-1]))} "
            f"{shlex.quote(repo.lower())}"
            for repo in repos
        ]
        return "\n".join(
            [
                "bounded=; status_bound=; command -v timeout >/dev/null && "
                f"bounded='timeout {REFRESH_FETCH_SECONDS}' "
                f"status_bound='timeout {REFRESH_STATUS_SECONDS}'",
                _REFRESH,
                *calls,
            ]
        )

    def start(
        self,
        files: object,
        identity: GitIdentity,
        boot: Callable[[], Awaitable[Boot]] | None = None,
        *,
        skip_setup: bool = False,
        refresh: Sequence[str] = (),
        record: Callable[[Mapping[str, JsonValue]], None] | None = None,
    ) -> None:
        """Ready the sandbox ``files`` reaches in the background, once ``boot`` says it has
        booted; without ``boot``, it already has. ``refresh`` names the repositories whose
        checkouts it brings up to date, and ``record`` takes what that did, for the trace."""
        if not isinstance(files, SandboxBackendProtocol):
            return
        self._boot = boot
        self._boot_retried = False
        self._booted = None if boot is None else asyncio.ensure_future(boot())
        self._setup_boot_failed = False
        if skip_setup:
            self._setup_args = None
            self._ready = None
            return
        self._refreshes = bool(refresh)
        self._setup_args = (files, identity, refresh, record)
        self._ready = asyncio.ensure_future(self._setup(files, identity, refresh, record))

    @property
    def refreshes(self) -> bool:
        """Whether the readying brings checkouts up to date, so a read waits for it."""
        return self._refreshes

    def refresh_report(self) -> list[str] | None:
        """What the finished refresh did, a line per repository, the first time it is asked;
        otherwise None."""
        if self._ready is None or not self._ready.done():
            return None
        report, self._report = self._report, None
        return report

    async def booted(self, *, retry: bool = True) -> None:
        """Wait for the sandbox to boot; raise ``SandboxUnavailableError`` with why it could not.

        When ``retry`` is true and the cached boot attempt failed, retries ``boot`` once so a
        sandbox that recovered after run start is not ended by a stale failure.
        """
        if self._booted is None:
            return
        current = self._booted
        boot = await asyncio.shield(current)
        if boot.error is None:
            return
        if retry and self._boot is not None:
            if self._booted is current and not self._boot_retried:
                self._boot_retried = True
                self._booted = asyncio.ensure_future(self._boot())
            if self._booted is not current:
                boot = await asyncio.shield(self._booted)
                if boot.error is None:
                    return
        raise SandboxUnavailableError(boot.error)

    async def done(self, *, retry: bool = True) -> None:
        await self.booted(retry=retry)
        if self._ready is not None and not self._ready.done():
            await asyncio.shield(self._ready)
        if retry and self._setup_boot_failed and self._setup_args is not None:
            self._setup_boot_failed = False
            self._ready = asyncio.ensure_future(self._setup(*self._setup_args))
        if self._ready is not None:
            await asyncio.shield(self._ready)

    async def _setup(
        self,
        files: SandboxBackendProtocol,
        identity: GitIdentity,
        refresh: Sequence[str],
        record: Callable[[Mapping[str, JsonValue]], None] | None,
    ) -> None:
        try:
            await self.booted(retry=False)
        except SandboxUnavailableError:
            # The calls that need the sandbox retry and report it.
            self._setup_boot_failed = True
            return
        command = self.command(identity)
        try:
            result = await files.aexecute(command)
        except Exception:
            logger.warning("Sandbox Git identity setup could not execute; retrying", exc_info=True)
            try:
                result = await files.aexecute(command)
            except Exception as exc:
                raise SandboxUnavailableError(
                    "Could not configure the sandbox Git identity"
                ) from exc
        if result.exit_code:
            raise SandboxUnavailableError(
                f"Could not configure the sandbox Git identity (exit {result.exit_code}): "
                f"{result.output[-500:]}"
            )
        if result.output.strip():
            logger.warning("Sandbox setup: %s", result.output[-500:].strip())
        if refresh:
            await self._refresh(files, refresh, record)

    async def _refresh(
        self,
        files: SandboxBackendProtocol,
        repos: Sequence[str],
        record: Callable[[Mapping[str, JsonValue]], None] | None,
    ) -> None:
        try:
            result = await files.aexecute(
                self.refresh_command(repos),
                timeout=(REFRESH_STATUS_SECONDS + REFRESH_FETCH_SECONDS + REFRESH_MERGE_SECONDS)
                * len(repos),
            )
        except Exception:
            logger.warning("Could not refresh the sandbox's checkouts", exc_info=True)
            if record is not None:
                record({"robin_checkout_refresh": ["failed"]})
            self._report = [f"{repo.lower()}: skipped, refresh failed" for repo in repos]
            return
        prefixes = tuple(f"{repo.lower()}: " for repo in repos)
        outcomes = [line for line in result.output.splitlines() if line.startswith(prefixes)]
        self._report = outcomes
        if record is not None:
            traced: list[JsonValue] = list(outcomes)
            record({"robin_checkout_refresh": traced})
        logger.info(
            "Brought the sandbox's checkouts up to date where it was safe",
            extra={"exit_code": result.exit_code, "output": result.output[-500:]},
        )


_SETUPS: Final = RunLocal(SandboxSetup)


def sandbox_setup(run: Run) -> SandboxSetup:
    """The readying of the sandbox ``run`` works in."""
    return _SETUPS.get(run)
