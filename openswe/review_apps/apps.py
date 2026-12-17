"""The apps a pull request's review does work for, and what it may write for them.

An app's manifest can declare a review step (``ReviewStep``): instructions, the
app-written collections the review may write, and whether it needs a browser. A
Robin admin adds apps to its reviews (``review_apps``). A review of a private repository,
whose preview runs only code its organization's members could push, then follows each
app's instructions, and writes only that app's declared collections, in the reviewed
repository's scope, under ``pulls/<number>/``: never another pull request's data.
An app whose step names ``paths`` is left out of a review whose pull request changes
none of them, so a docs change never starts a frontend capture.
"""

import asyncio
import hashlib
import json
import logging
import posixpath
from collections.abc import Mapping
from dataclasses import dataclass, replace
from html import escape
from io import BytesIO
from typing import ClassVar, Self
from uuid import UUID, uuid7

import httpx2
from PIL import Image
from pydantic import TypeAdapter

from openswe.dashboard.settings_cache import cached_settings
from openswe.github.changed_files import FileList
from openswe.github.http import GitHubAppUnavailable
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest
from openswe.github.repo_names import normalize_repo_full_name
from openswe.github.repositories import Repository
from openswe.plugins.manifest import ReviewStep
from openswe.plugins.records import (
    ATTACHMENT_TYPES,
    MAX_ATTACHMENT_BYTES,
    MAX_DOCUMENT_BYTES,
    AppVersion,
    AttachmentName,
    DocumentKey,
    DocumentScope,
    PluginApps,
    PluginDocuments,
)
from openswe.review_apps.triage import AppTriage
from openswe.run_config import RunConfig
from openswe.sandboxes.state import get_sandbox_backend
from openswe.utils.dashboard_links import DashboardLinks
from openswe.utils.json_types import JsonObject

# Where a review's browser saves the screenshots run code takes, in the run's sandbox.
WORKSPACE = "/workspace/"
MAX_FILES = 72
# Past this, decoding a PNG to re-encode it costs more memory than the space is worth.
MAX_RECODED_PIXELS = 16_000_000
# GitHub lists at most 3,000 of a pull request's files, 100 a page; triage judges those.
_FILE_PAGES = 30
_KEY = TypeAdapter(DocumentKey)
_NAME = TypeAdapter(AttachmentName)

logger = logging.getLogger(__name__)


class ChangedFilesUnavailable(Exception):
    """GitHub wouldn't list a pull request's files, so whether an app's ``paths`` cover it
    is unknown; work that would start the app tries again rather than give up."""


@dataclass(frozen=True, slots=True)
class SandboxFile:
    """A file a review saved in its sandbox, of a type an app may keep."""

    content: bytes
    content_type: str

    @staticmethod
    def checked_path(path: str) -> str:
        """``path`` when it names a file under the sandbox's workspace."""
        if not path.startswith(WORKSPACE) or posixpath.normpath(path) != path:
            raise ValueError(f"{path}: a file is an absolute path under {WORKSPACE}")
        return path

    @classmethod
    def of(cls, path: str, content: bytes) -> Self:
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"{path}: a file is at most 8 MiB")
        content_type = cls._sniffed(content)
        if content_type not in ATTACHMENT_TYPES:
            raise ValueError(f"{path}: a file is a PNG, JPEG, WebP or GIF image, or a WebM or MP4")
        return cls(content, content_type)

    @classmethod
    async def read(cls, thread_id: str, paths: list[str]) -> dict[str, Self]:
        """The files at ``paths`` in the thread's sandbox."""
        unique = list(dict.fromkeys(cls.checked_path(path) for path in paths))
        if not unique:
            return {}
        backend = await get_sandbox_backend(thread_id)
        found: dict[str, Self] = {}
        for path, download in zip(unique, await backend.adownload_files(unique), strict=True):
            if download.content is None:
                raise ValueError(f"could not read {path}: {download.error}")
            found[path] = cls.of(path, download.content)
        return found

    def dimensions(self) -> tuple[int, int]:
        """The size of a verified screenshot."""
        try:
            with Image.open(BytesIO(self.content)) as image:
                if image.width * image.height > MAX_RECODED_PIXELS:
                    raise ValueError("A screenshot is at most 16 megapixels")
                image.verify()
                return image.size
        except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ValueError("A screenshot pair needs two valid images") from exc

    def kept(self) -> Self:
        """This file as an app keeps it: a PNG becomes a lossless WebP, often a quarter of the
        size with every pixel unchanged, unless that is no smaller or would lose something."""
        header = self.content[12:25]
        if (
            self.content_type != "image/png"
            or len(header) < 13
            or header[:4] != b"IHDR"
            # WebP keeps 8 bits a channel, so a 16-bit PNG stays as it is.
            or header[12] > 8
        ):
            return self
        try:
            with Image.open(BytesIO(self.content)) as image:
                if (
                    getattr(image, "is_animated", False)
                    or image.width * image.height > MAX_RECODED_PIXELS
                ):
                    return self
                output = BytesIO()
                image.save(
                    output,
                    format="WEBP",
                    lossless=True,
                    exact=True,
                    icc_profile=image.info.get("icc_profile"),
                )
        except OSError, ValueError, Image.DecompressionBombError:
            return self
        webp = output.getvalue()
        if len(webp) >= len(self.content):
            return self
        return replace(self, content=webp, content_type="image/webp")

    @staticmethod
    def _sniffed(content: bytes) -> str | None:
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if content.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if content.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            return "image/webp"
        if content.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/webm"
        if content[4:8] == b"ftyp":
            return "video/mp4"
        return None


@dataclass(frozen=True, slots=True)
class ReviewApp:
    """An app enabled for reviews, as the release an admin approved describes it."""

    id: UUID
    release: UUID
    name: str
    display_name: str
    step: ReviewStep

    @classmethod
    def of(cls, release: AppVersion) -> Self | None:
        """The app as ``release`` has reviews work for it; None when it has no review step."""
        step = release.manifest.review
        if step is None:
            return None
        manifest = release.manifest
        return cls(release.app, release.id, manifest.name, manifest.display_name, step)

    def result_url(self, repository: str, number: int) -> str | None:
        base = DashboardLinks.base_url()
        if not base or self.step.path is None:
            return None
        repository = normalize_repo_full_name(repository).lower()
        path = self.step.path.replace("{repository}", repository).replace("{number}", str(number))
        ReviewStep.checked_result_path(path)
        return f"{base}/agents/plugins/{self.name}{path}"

    @staticmethod
    async def describe(pinned: Mapping[UUID, UUID]) -> list[JsonObject]:
        """Each app as an admin reads it: the review step of the release they approved, and
        the number of a newer release, which reviews follow only once an admin adds it."""
        approved = {release.app: release for release in await PluginApps.releases(pinned)}
        described: list[JsonObject] = []
        for app, release_id in pinned.items():
            release = approved.get(app)
            newest = await PluginApps.newest_release(app)
            step = release.manifest.review if release is not None else None
            newer = (
                newest
                if newest is not None
                and newest.manifest.review is not None
                and (release is None or newest.number > release.number)
                else None
            )
            described.append(
                {
                    "id": str(app),
                    "release": str(release_id),
                    "name": release.manifest.name if release is not None else None,
                    "release_number": release.number if release is not None else None,
                    "review_step": step is not None,
                    "browser": bool(step and step.browser),
                    "writes": list(step.writes) if step else [],
                    "newer_release_number": newer.number if newer is not None else None,
                }
            )
        return described


@dataclass(frozen=True, slots=True)
class ReviewAppResult:
    app: ReviewApp
    repository: str
    number: int
    head_sha: str
    collection: str
    key: str

    @property
    def url(self) -> str | None:
        return self.app.result_url(self.repository, self.number)

    @property
    def marker(self) -> str:
        identity = f"{self.app.id}:{self.repository}:{self.collection}:{self.key}:{self.head_sha}"
        return f"<!-- robin-app-result:{hashlib.sha256(identity.encode()).hexdigest()} -->"

    def render(self) -> str:
        return f'<a href="{escape(self.url or "", quote=True)}">{escape(self.app.display_name)}</a>\n{self.marker}'


@dataclass(frozen=True, slots=True)
class ReviewApps:
    """The apps one review does work for, and the pull request it reviews."""

    apps: tuple[ReviewApp, ...]
    repository: str
    number: int
    # Other configured apps, left out because the pull request changes none of their
    # paths, because their triage found nothing to review (``skips``), or because GitHub
    # wouldn't list its files when ``files_read`` is False.
    passed: tuple[ReviewApp, ...] = ()
    files_read: bool = True
    skips: tuple[tuple[UUID, str], ...] = ()
    # Saves still running, held so a cancelled call's save is not collected mid-write.
    _saving: ClassVar[set[asyncio.Task[str]]] = set()

    @classmethod
    async def of(cls, cfg: RunConfig) -> Self | None:
        """The apps this review works for; None when it works for none."""
        found = await cls.triaged(cfg)
        return found if found is not None and found.apps else None

    @classmethod
    async def configured(cls, cfg: RunConfig) -> Self | None:
        """Every app a review of this pull request may work for, before its paths, triage or
        preview leave any out; None when none are configured. Each run of a review thread
        offers all their tools and instructions, so its prompt stays the same from run to
        run and keeps the provider's cache, and works only for those ``of`` gives."""
        if cfg.is_eval or cfg.repo is None or cfg.pr_number is None:
            return None
        pinned = (await cached_settings()).review_app_releases
        if not pinned:
            return None
        name = f"{cfg.repo.owner}/{cfg.repo.name}"
        repository = await Repository.get(name)
        if repository is None or repository.private is not True:
            return None
        normalized = normalize_repo_full_name(name).lower()
        apps = tuple(
            app
            for release in await PluginApps.releases(pinned)
            if (app := ReviewApp.of(release)) is not None
            and app.step.supports_repository(normalized)
        )
        if not apps:
            return None
        return cls(apps, normalized, cfg.pr_number)

    @classmethod
    async def triaged(cls, cfg: RunConfig) -> Self | None:
        """Split apps by path and triage, leaving browser work to an eligible preview run."""
        if (
            cfg.repo is None
            or cfg.pr_number is None
            or not cfg.head_sha
            or (configured := await cls.configured(cfg)) is None
        ):
            return None
        apps = configured.apps
        if (
            cfg.reviewer_event != "preview_ready"
            and not cfg.review_apps_inline
            and configured.browses
            and await cls.previews_browse(cfg.repo.owner, cfg.repo.name)
        ):
            apps = tuple(app for app in apps if not app.step.browser)
        if not apps:
            return None
        repository_name = configured.repository
        files = (
            await cls.listed_files(cfg.repo.owner, cfg.repo.name, cfg.pr_number)
            if any(app.step.paths or app.step.triage for app in apps)
            else []
        )
        names = None if files is None else cls.names(files)
        covered = tuple(
            app
            for app in apps
            if not app.step.paths or (names is not None and app.step.covers(names))
        )
        skips: list[tuple[UUID, str]] = []
        triaging = [app for app in covered if app.step.triage]
        if triaging and files and (base_sha := await cls.base_at_head(cfg)) is not None:
            for app in triaging:
                triage = AppTriage(app, repository_name, cfg.pr_number, base_sha, cfg.head_sha)
                if (reason := await triage.skip_reason(files)) is not None:
                    skips.append((app.id, reason))
        skipped = {app for app, _ in skips}
        working = tuple(app for app in covered if app.id not in skipped)
        return cls(
            working,
            repository_name,
            cfg.pr_number,
            tuple(app for app in apps if app not in working),
            files_read=files is not None,
            skips=tuple(skips),
        )

    @staticmethod
    async def previews_browse(owner: str, repo: str) -> bool:
        """Whether runs for deployed previews do the repository's browsing apps' work."""
        from openswe.github.webhook import PreviewReady

        return bool(await PreviewReady.checks({"owner": owner, "name": repo}))

    @staticmethod
    async def base_at_head(cfg: RunConfig) -> str | None:
        """The pull request's base, while its head is still the review's; None otherwise."""
        if cfg.repo is None or cfg.pr_number is None:
            return None
        try:
            async with PullRequestClient.as_app(
                cfg.repo.owner, cfg.repo.name, cfg.pr_number
            ) as pull:
                tips = await pull.tips()
        except GitHubAppUnavailable, httpx2.HTTPError, ValueError:
            logger.warning(
                "Could not read a pull request's head for its review apps' triage",
                extra={"pr_number": cfg.pr_number},
                exc_info=True,
            )
            return None
        return tips.base_sha if tips is not None and tips.head_sha == cfg.head_sha else None

    def skip_reason(self, app: UUID) -> str | None:
        """Why triage left ``app`` out; None when it didn't."""
        return dict(self.skips).get(app)

    def left_out(self, app: UUID) -> str | None:
        """Why the review skips ``app``, by its triage or its paths; None when it doesn't."""
        from openswe.review_apps.outcomes import PASSED_REASON

        if not self.files_read or all(found.id != app for found in self.passed):
            return None
        return self.skip_reason(app) or PASSED_REASON

    async def record_skips(self, run_id: str, head_sha: str) -> None:
        """Record each browsing app the review skips as skipped at ``head_sha``."""
        from openswe.review_apps.outcomes import ReviewOutcomes

        for app in self.passed:
            outcomes = ReviewOutcomes(app.id, self.repository, self.number)
            reason = self.left_out(app.id)
            if app.step.browser and reason is not None and not await outcomes.closed():
                await outcomes.passed(run_id, head_sha, files_read=True, reason=reason)

    @classmethod
    async def changed_files(cls, owner: str, repo: str, number: int) -> list[str] | None:
        """The pull request's changed paths as GitHub lists them, at most 3,000, a rename's
        old path included; None when GitHub won't answer even after retrying."""
        files = await cls.listed_files(owner, repo, number)
        return None if files is None else cls.names(files)

    @staticmethod
    async def listed_files(owner: str, repo: str, number: int) -> FileList | None:
        """The pull request's changed files as GitHub lists them, with their patches, at most
        3,000; None when GitHub won't answer even after retrying."""
        try:
            async with PullRequestClient.as_app(owner, repo, number) as pull:
                return await pull.files(max_pages=_FILE_PAGES)
        except GitHubAppUnavailable, httpx2.HTTPError, ValueError:
            logger.warning(
                "Could not list a pull request's files for its review apps",
                extra={"pr_repo_full_name": f"{owner}/{repo}", "pr_number": number},
                exc_info=True,
            )
            return None

    @staticmethod
    def names(files: FileList) -> list[str]:
        """The paths of ``files``, a rename's old path included."""
        return [
            path
            for file in files
            for key in ("filename", "previous_filename")
            if isinstance(path := file.get(key), str) and path
        ]

    async def results(self, run_id: str, head_sha: str) -> tuple[ReviewAppResult, ...]:
        from openswe.review_apps.outcomes import ReviewOutcomes

        results: list[ReviewAppResult] = []
        for app in self.apps:
            if app.result_url(self.repository, self.number) is None:
                continue
            outcomes = ReviewOutcomes(app.id, self.repository, self.number)
            outcome = await outcomes.get(run_id)
            if (
                outcome is not None
                and outcome.head_sha == head_sha
                and outcome.status == "complete"
                and outcome.collection is not None
                and outcome.collection in app.step.writes
                and outcome.document_key is not None
                and outcome.document_key.startswith(f"pulls/{self.number}/")
                and await outcomes.has_result(outcome)
            ):
                results.append(
                    ReviewAppResult(
                        app,
                        self.repository,
                        self.number,
                        head_sha,
                        outcome.collection,
                        outcome.document_key,
                    )
                )
        return tuple(results)

    @property
    def browses(self) -> bool:
        return any(app.step.browser for app in self.apps)

    @property
    def may_browse(self) -> bool:
        """Whether an app left out only because the files couldn't be read browses."""
        return not self.files_read and any(app.step.browser for app in self.passed)

    @property
    def writes(self) -> bool:
        return any(app.step.writes for app in self.apps)

    def app(self, app_id: str) -> ReviewApp:
        """The app by id, since names can repeat across publishers."""
        for app in self.apps:
            if str(app.id) == app_id.strip().lower():
                return app
        works_for = ", ".join(f"{app.name} ({app.id})" for app in self.apps)
        raise ValueError(f"this review works for {works_for}, not {app_id!r}")

    def key(self, key: str) -> str:
        """``key`` under this pull request's ``pulls/<number>/``; one ending in ``/`` gets a
        time-ordered id, so the newest of a prefix reads first in descending key order."""
        prefix = f"pulls/{self.number}/"
        if not key.startswith(prefix):
            raise ValueError(f"a review writes only keys under {prefix}")
        return _KEY.validate_python(f"{key}{uuid7()}" if key.endswith("/") else key)

    async def save(
        self,
        app_id: str,
        collection: str,
        key: str,
        document: JsonObject,
        files: Mapping[str, SandboxFile],
    ) -> str:
        """Writes ``document``, then ``files`` as its attachments; returns its key.

        A cancelled call leaves the save to finish, so its document never lacks its files
        for a reason the review could not see.
        """
        app = self.app(app_id)
        if collection in PluginDocuments.REVIEW_RECORDS:
            raise ValueError("Review outcomes are recorded by the review, not written as documents")
        if collection not in app.step.writes:
            raise ValueError(f"{app.name} has reviews write only {', '.join(app.step.writes)}")
        stored_key = self.key(key)
        if len(json.dumps(document).encode()) > MAX_DOCUMENT_BYTES:
            raise ValueError("a document is at most 256 kB")
        if len(files) > MAX_FILES:
            raise ValueError(f"a document has at most {MAX_FILES} files")
        names = {_NAME.validate_python(name): file for name, file in files.items()}
        kept = await asyncio.gather(*(asyncio.to_thread(file.kept) for file in names.values()))
        task = asyncio.ensure_future(
            self._write(
                app.id, collection, stored_key, document, dict(zip(names, kept, strict=True))
            )
        )
        ReviewApps._saving.add(task)
        task.add_done_callback(ReviewApps._saving.discard)
        return await asyncio.shield(task)

    async def _write(
        self,
        app: UUID,
        collection: str,
        key: str,
        document: JsonObject,
        files: Mapping[str, SandboxFile],
    ) -> str:
        documents = PluginDocuments(app)
        scope = DocumentScope(repository=self.repository)
        await documents.put(collection, scope, key, document, by=None)
        try:
            for name, file in files.items():
                attached = await documents.attach(
                    collection, scope, key, name, file.content_type, file.content, by=None
                )
                if attached is None:
                    raise ValueError(f"{key} was deleted while its files were saved")
        except BaseException:
            # A document never stays without the files it names.
            await documents.delete(collection, scope, key)
            raise
        if await self._closed():
            # Closing deleted what reviews saved for the pull request before this landed.
            await documents.delete(collection, scope, key)
            raise ValueError("the pull request closed, so nothing was kept for it")
        return key

    async def _closed(self) -> bool:
        owner, _, repo = self.repository.partition("/")
        stored = await PullRequest.get(owner, repo, self.number)
        return stored is not None and stored.state in ("closed", "merged")
