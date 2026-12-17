"""What an app says about itself, inside its own bundle.

An app is one self-contained HTML file, built anywhere: in a thread's sandbox,
in CI, on a laptop. Its manifest is a JSON script in that file,
``<script type="application/openswe-plugin+json">``, read when a version is
published. The web UI runs the file in a sandboxed frame; none of it runs on
the backend.
"""

import json
import re
from collections.abc import Iterable
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

MANIFEST_TYPE = "application/openswe-plugin+json"
MAX_BUNDLE_BYTES = 64_000_000

PluginName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")]

MAX_MANIFEST_CHARS = 64_000
# A tag's attributes stop at the next "<", so each character is scanned once whatever the
# file holds; "[^>]*" would rescan the rest of the file from every "<script".
_SCRIPT_TAG = re.compile(r"<script\b([^<>]*)>", re.IGNORECASE)
_MANIFEST_ATTRIBUTE = re.compile(
    r"\btype=[\"']" + re.escape(MANIFEST_TYPE) + r"[\"']", re.IGNORECASE
)
_SCRIPT_END = re.compile(r"</script>", re.IGNORECASE)


class PluginPermission(StrEnum):
    """What a plugin may ask the web UI to do for the person using it."""

    STORAGE = "storage"
    """Keep documents and their attachments: private to that person, or shared per GitHub repository."""
    GITHUB_READ = "github:read"
    """Read files, trees, branches, history and pull requests in its repositories, and search their pull requests."""
    GITHUB_WRITE = "github:write"
    """Create branches, commit files and open pull requests in its repositories."""
    AGENT = "agent"
    """Chat with an agent in a dock beside the plugin, which can call tools the plugin provides."""
    REALTIME = "realtime"
    """Join live rooms: broadcast updates and presence to others with the same access."""
    THREADS_READ = "threads:read"
    """List and read agent threads the person may read: summaries, messages and published artifacts."""


SidebarIcon = Literal[
    "puzzle-piece",
    "notebook",
    "file-text",
    "book-open",
    "kanban",
    "chart-bar",
    "chat-circle",
    "calendar",
    "lightbulb",
    "images",
    "siren",
    "robot",
]


class SidebarEntry(BaseModel):
    label: str = Field(min_length=1, max_length=24)
    icon: SidebarIcon = "puzzle-piece"


CollectionName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class CollectionRules(BaseModel):
    """Who may change one of the app's storage collections; anyone who may read it reads it."""

    write: Literal["people", "app"] = "people"
    """``people``: anyone using the app who may read the scope. ``app``: only the app's own
    server-side work; people read it but can't change it."""


ReviewRepository = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")]

ReviewPath = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class ReviewStep(BaseModel):
    """What the app has a pull request's review do for it, once a workspace adds it to reviews.

    The review follows ``instructions`` beside its own, writes only the collections in
    ``writes`` (each app-written, so people cannot forge what it saves), and gets the
    thread's browser when ``browser`` asks for it. With ``paths``, glob patterns where
    ``**`` spans folders and a leading ``!`` excludes, it does this only for a pull
    request that changes a file one pattern matches and no ``!`` pattern does. With
    ``triage``, a cheap model first reads the diff of those files and leaves the app out
    when it finds nothing the step needs to look at.
    """

    instructions: str = Field(min_length=1, max_length=16_000)
    writes: list[CollectionName] = Field(default_factory=list, max_length=8)
    browser: bool = False
    comparisons: bool = False
    path: str | None = Field(default=None, min_length=1, max_length=512)
    repositories: list[ReviewRepository] = Field(default_factory=list, max_length=64)
    paths: list[ReviewPath] = Field(default_factory=list, max_length=64)
    triage: str | None = Field(default=None, min_length=1, max_length=4_000)

    @model_validator(mode="after")
    def _comparisons_save_evidence(self) -> Self:
        if self.comparisons and not (self.browser and self.writes):
            raise ValueError("review.comparisons requires a browser and a writable collection")
        return self

    def supports_repository(self, repository: str) -> bool:
        return not self.repositories or any(
            name.lower() == repository.lower() for name in self.repositories
        )

    @field_validator("path")
    @classmethod
    def checked_result_path(cls, path: str | None) -> str | None:
        if path is None:
            return None
        literal = path.replace("{repository}", "repository").replace("{number}", "1")
        if (
            not re.fullmatch(r"/[A-Za-z0-9_./-]*", literal)
            or "//" in literal
            or any(part in (".", "..") for part in literal.split("/"))
        ):
            raise ValueError("review.path must be a local path with only {repository} and {number}")
        return path

    @field_validator("paths")
    @classmethod
    def _includes_something(cls, paths: list[str]) -> list[str]:
        if paths and all(path.startswith("!") for path in paths):
            raise ValueError("paths needs a pattern that includes files, not only ! ones")
        return paths

    def covers(self, files: Iterable[str]) -> bool:
        """Whether a pull request changing ``files`` is one this step works on."""
        return not self.paths or any(self.matches(file) for file in files)

    def matches(self, file: str) -> bool:
        """Whether ``file`` is one ``paths`` names; every file when there are none."""
        found = PurePosixPath(file)
        included = [path for path in self.paths if not path.startswith("!")]
        excluded = [path[1:] for path in self.paths if path.startswith("!")]
        return not self.paths or (
            any(found.full_match(path) for path in included)
            and not any(found.full_match(path) for path in excluded)
        )

    @field_validator("instructions", "triage")
    @classmethod
    def _stays_in_its_block(cls, instructions: str | None) -> str | None:
        # Models read them inside <app>…</app>, which they may not close early.
        if instructions is not None and "</app" in instructions.lower():
            raise ValueError("review instructions may not contain </app")
        return instructions


class PluginManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: PluginName
    display_name: str = Field(alias="displayName", min_length=1, max_length=48)
    version: str = Field(min_length=1, max_length=32)
    description: str = Field(default="", max_length=280)
    sidebar: SidebarEntry
    permissions: list[PluginPermission] = []
    collections: dict[CollectionName, CollectionRules] = Field(default_factory=dict, max_length=64)
    """Rules for collections that need any; the rest are written by people."""
    review: ReviewStep | None = None
    """What reviews do for the app in workspaces that add it to them."""

    @model_validator(mode="after")
    def _review_writes_app_collections(self) -> Self:
        if self.review is not None:
            people = [name for name in self.review.writes if not self.app_writes(name)]
            if people:
                raise ValueError(
                    f"a review writes only app-written collections; mark {', '.join(people)} "
                    '"write": "app"'
                )
        return self

    def app_writes(self, collection: str) -> bool:
        rules = self.collections.get(collection)
        return rules is not None and rules.write == "app"

    @property
    def tool_prefix(self) -> str:
        """What the names of the plugin's tools start with: no built-in tool name has ``__``."""
        return f"{self.name}__"


class BundleError(ValueError):
    """A file that is not an app Open SWE can run."""


def read_bundle(html: str) -> PluginManifest:
    """The manifest inside ``html``, once the file is one Open SWE can store and run."""
    if len(html.encode()) > MAX_BUNDLE_BYTES:
        raise BundleError(f"an app is at most {MAX_BUNDLE_BYTES} bytes")
    if "\x00" in html:
        raise BundleError("the file contains NUL characters; escape them as \\u0000")
    opening = next(
        (tag for tag in _SCRIPT_TAG.finditer(html) if _MANIFEST_ATTRIBUTE.search(tag.group(1))),
        None,
    )
    closing = _SCRIPT_END.search(html, opening.end()) if opening else None
    if opening is None or closing is None:
        raise BundleError(f'the file has no <script type="{MANIFEST_TYPE}"> manifest')
    text = html[opening.end() : closing.start()]
    if len(text) > MAX_MANIFEST_CHARS:
        raise BundleError(f"the manifest is at most {MAX_MANIFEST_CHARS} characters")
    try:
        return PluginManifest.model_validate(json.loads(text))
    except (ValueError, ValidationError) as exc:
        raise BundleError(f"the manifest is not valid: {exc}") from exc
