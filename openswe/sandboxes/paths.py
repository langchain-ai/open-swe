"""Helpers for resolving portable writable paths inside sandboxes."""

import logging
import posixpath
import shlex
from collections.abc import AsyncIterable, Iterable
from dataclasses import dataclass

from deepagents.backends.protocol import SandboxBackendProtocol
from runtime_api import sandbox_setup

logger = logging.getLogger(__name__)

_WORK_DIR_CACHE_ATTR = "_open_swe_resolved_work_dir"
_PROVIDER_ATTR_NAMES = ("sandbox", "_sandbox", "_backend")
WORKSPACE_DIR = sandbox_setup.WORK_DIR


async def resolve_repo_dir(sandbox_backend: SandboxBackendProtocol, repo_name: str) -> str:
    """Resolve the repository directory for a sandbox backend."""
    if not repo_name:
        raise ValueError("repo_name must be a non-empty string")

    work_dir = await resolve_sandbox_work_dir(sandbox_backend)
    return posixpath.join(work_dir, repo_name)


@dataclass(frozen=True)
class CheckoutSearch:
    """Where a repository's checkout is: its prepared directory, the workspace, or a legacy home."""

    work_dir: str
    repo_name: str

    @property
    def repo_dir(self) -> str:
        return posixpath.join(self.work_dir, self.repo_name)

    @property
    def command(self) -> str:
        """Prints the checkout found away from ``repo_dir``; fails when there is none."""
        workspace_repo = shlex.quote(posixpath.join(WORKSPACE_DIR, self.repo_name))
        name = shlex.quote(posixpath.basename(self.repo_name))
        return (
            f"test -e {shlex.quote(self.repo_dir)}/.git || "
            f"{{ test -e {shlex.quote(self.work_dir)}/.git && printf %s {shlex.quote(self.work_dir)}; }} || "
            f"{{ test -e {workspace_repo}/.git && printf %s {workspace_repo}; }} || "
            f'{{ test -e "$HOME"/{name}/.git && printf %s "$HOME"/{name}; }}'
        )

    def found(self, output: str, exit_code: int | None) -> str:
        """The checkout ``command`` reported."""
        checkout_dir = _normalize_path(output) if exit_code == 0 else None
        return checkout_dir or self.repo_dir


async def resolve_checkout_dir(
    sandbox_backend: SandboxBackendProtocol, work_dir: str, repo_name: str
) -> str:
    """Resolve a checkout from its prepared directory, workspace, or legacy home."""
    search = CheckoutSearch(work_dir, repo_name)
    result = await sandbox_backend.aexecute(search.command)
    return search.found(result.output, result.exit_code)


async def resolve_sandbox_work_dir(sandbox_backend: SandboxBackendProtocol) -> str:
    """Resolve a writable base directory for repository operations."""
    cached_work_dir = getattr(sandbox_backend, _WORK_DIR_CACHE_ATTR, None)
    declared = declared_work_dir(sandbox_backend)
    if (
        isinstance(cached_work_dir, str)
        and cached_work_dir
        and (not declared or cached_work_dir == declared)
    ):
        return cached_work_dir

    checked_candidates: list[str] = []
    async for candidate in _iter_work_dir_candidates(sandbox_backend):
        checked_candidates.append(candidate)
        if await _is_writable_directory(sandbox_backend, candidate):
            # A fallback is re-probed so a later /workspace replaces it.
            if candidate in (WORKSPACE_DIR, declared_work_dir(sandbox_backend)):
                _cache_work_dir(sandbox_backend, candidate)
            return candidate

    msg = "Failed to resolve a writable sandbox work directory"
    if checked_candidates:
        msg = f"{msg}. Candidates checked: {', '.join(checked_candidates)}"
    raise RuntimeError(msg)


async def _iter_work_dir_candidates(sandbox_backend: SandboxBackendProtocol) -> AsyncIterable[str]:
    seen: set[str] = set()

    for candidate in _iter_provider_paths(sandbox_backend, "get_work_dir"):
        if candidate not in seen:
            seen.add(candidate)
            yield candidate

    if WORKSPACE_DIR not in seen:
        seen.add(WORKSPACE_DIR)
        yield WORKSPACE_DIR

    shell_work_dir = await _resolve_shell_path(sandbox_backend, "pwd")
    if shell_work_dir and shell_work_dir not in seen:
        seen.add(shell_work_dir)
        yield shell_work_dir

    for candidate in _iter_provider_paths(
        sandbox_backend,
        "get_user_home_dir",
        "get_user_root_dir",
    ):
        if candidate not in seen:
            seen.add(candidate)
            yield candidate

    shell_home_dir = await _resolve_shell_path(sandbox_backend, "printf '%s' \"$HOME\"")
    if shell_home_dir and shell_home_dir not in seen:
        seen.add(shell_home_dir)
        yield shell_home_dir


def _iter_provider_paths(
    sandbox_backend: SandboxBackendProtocol,
    *method_names: str,
) -> Iterable[str]:
    for provider in _iter_path_providers(sandbox_backend):
        for method_name in method_names:
            path = _call_path_method(provider, method_name)
            if path:
                yield path


def _iter_path_providers(sandbox_backend: SandboxBackendProtocol) -> Iterable[object]:
    yield sandbox_backend
    for attr_name in _PROVIDER_ATTR_NAMES:
        provider = getattr(sandbox_backend, attr_name, None)
        if provider is not None:
            yield provider


def _call_path_method(provider: object, method_name: str) -> str | None:
    method = getattr(provider, method_name, None)
    if not callable(method):
        return None

    try:
        value = method()
        return _normalize_path(value if isinstance(value, str) else None)
    except Exception:
        logger.debug("Failed to call %s on %s", method_name, type(provider).__name__, exc_info=True)
        return None


async def _resolve_shell_path(
    sandbox_backend: SandboxBackendProtocol,
    command: str,
) -> str | None:
    result = await sandbox_backend.aexecute(command)
    if result.exit_code != 0:
        return None
    return _normalize_path(result.output)


def _normalize_path(raw_path: str | None) -> str | None:
    if raw_path is None:
        return None

    path = raw_path.strip()
    if not path or not path.startswith("/"):
        return None

    return posixpath.normpath(path)


async def _is_writable_directory(
    sandbox_backend: SandboxBackendProtocol,
    directory: str,
) -> bool:
    safe_directory = shlex.quote(directory)
    result = await sandbox_backend.aexecute(f"test -d {safe_directory} && test -w {safe_directory}")
    return result.exit_code == 0


def forget_work_dir(sandbox_backend: object) -> None:
    """Drop a cached work dir once the checkout behind the backend has moved."""
    vars(sandbox_backend).pop(_WORK_DIR_CACHE_ATTR, None)


def declared_work_dir(sandbox_backend: SandboxBackendProtocol) -> str | None:
    """The work dir the sandbox's provider names, before any probing."""
    return next(iter(_iter_provider_paths(sandbox_backend, "get_work_dir")), None)


def remember_work_dir(sandbox_backend: SandboxBackendProtocol, work_dir: str) -> None:
    """Record a work dir already known to be writable, so no run probes it again."""
    _cache_work_dir(sandbox_backend, work_dir)


def _cache_work_dir(sandbox_backend: SandboxBackendProtocol, work_dir: str) -> None:
    try:
        setattr(sandbox_backend, _WORK_DIR_CACHE_ATTR, work_dir)
    except Exception:
        logger.debug("Failed to cache sandbox work dir on %s", type(sandbox_backend).__name__)
