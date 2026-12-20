"""Robin's authorized skill-management shim over Context Hub files."""

import asyncio
import logging
import re
import unicodedata
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import UUID

import yaml
from fastapi import HTTPException
from langsmith import Client
from pydantic import BaseModel, Field, JsonValue, field_validator
from runtime_api.skill_hub import SkillHubSettings

from openswe.config import ENV
from openswe.users.models import User

if TYPE_CHECKING:
    from deepagents.backends.context_hub import ContextHubBackend

MAX_SKILL_NAME_CHARS = 64
MAX_SKILL_DESCRIPTION_CHARS = 1024
MAX_SKILL_FILES = 50
MAX_SKILL_FILE_CHARS = 100_000
MAX_SKILL_INSTRUCTIONS_CHARS = MAX_SKILL_FILE_CHARS
DEFAULT_SKILLS_PAGE_SIZE = 100
MAX_SKILLS_PAGE_SIZE = 100
MAX_ORGANIZATION_SKILLS = 1000
_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_HUB_PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
logger = logging.getLogger(__name__)


class SkillUpdate(BaseModel):
    description: str = Field(min_length=1, max_length=MAX_SKILL_DESCRIPTION_CHARS)
    instructions: str = Field(default="", max_length=MAX_SKILL_INSTRUCTIONS_CHARS)

    @field_validator("description")
    @classmethod
    def _non_empty_description(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("description cannot be empty")
        return value


class SkillCreate(SkillUpdate):
    name: str = Field(min_length=1, max_length=MAX_SKILL_NAME_CHARS)

    def content(self) -> str:
        # YAML, not JSON, quoting: JSON escapes emoji as surrogate pairs YAML can't rejoin.
        # Readable text where it reads back unchanged; escapes otherwise, since a literal
        # U+0085 is read back as a line break.
        metadata = {"name": self.name, "description": self.description}
        for readable in (True, False):
            frontmatter = yaml.safe_dump(
                metadata, allow_unicode=readable, sort_keys=False, width=10**9
            )
            if yaml.safe_load(frontmatter) == metadata:
                break
        return f"---\n{frontmatter}---\n\n{self.instructions.strip()}\n"

    def file_payload(self, content: str) -> dict[str, JsonValue]:
        return {
            **self.model_dump(),
            "content": content,
            "encoding": "utf-8",
            "sha256": sha256(content.encode()).hexdigest(),
        }

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        value = value.strip()
        if not _SKILL_NAME_RE.fullmatch(value):
            raise ValueError("name must use lowercase letters, numbers, and single hyphens")
        return value


class SkillFiles(BaseModel):
    """Text files a skill keeps beside its SKILL.md, keyed by path relative to its folder."""

    files: dict[str, str] = Field(default_factory=dict, max_length=MAX_SKILL_FILES)

    @field_validator("files")
    @classmethod
    def _valid_files(cls, value: dict[str, str]) -> dict[str, str]:
        for path, text in value.items():
            parts = path.split("/")
            if (
                path == "SKILL.md"
                or unicodedata.normalize("NFC", path) != path
                or any(char in '\\<>:"|?*' or ord(char) < 32 or char == "\x7f" for char in path)
                or any(part in {"", ".", ".."} or part[-1:] in {".", " "} for part in parts)
            ):
                raise ValueError(f"Invalid skill file path: {path}")
            if len(text) > MAX_SKILL_FILE_CHARS:
                raise ValueError(f"{path} exceeds the {MAX_SKILL_FILE_CHARS} character limit")
        return value


class HubSkills:
    def __init__(self, backend: ContextHubBackend, owner: UUID | None) -> None:
        self.backend = backend
        self.owner = owner

    @classmethod
    @asynccontextmanager
    async def open(cls, owner: UUID | None = None) -> AsyncGenerator[HubSkills]:
        from deepagents.backends.context_hub import ContextHubBackend

        try:
            settings = await SkillHubSettings.from_env()
            repo = cls.repo(owner)
        except ValueError as exc:
            raise HTTPException(503, "Skills Hub configuration is missing or invalid") from exc
        client = Client(
            api_url=settings.endpoint,
            api_key=settings.api_key.get_secret_value(),
            workspace_id=str(settings.workspace_id),
            auto_batch_tracing=False,
        )
        try:
            yield cls(ContextHubBackend(repo, client=client), owner)
        finally:
            await asyncio.to_thread(client.close)

    @staticmethod
    def repo(owner: UUID | None = None) -> str:
        """Resolve the appropriate shared or per-owner Context Hub repository."""
        prefix = ENV.ROBIN_ORG_SKILLS_HUB_PREFIX.optional() if owner is None else None
        if prefix is None:
            prefix = ENV.ROBIN_SKILLS_HUB_PREFIX.optional()
        if prefix is None:
            environment = (ENV.OPENSWE_ENV.optional() or "local").strip().lower()
            prefix = (
                "robin-skills"
                if environment in {"production", "prod"}
                else f"robin-skills-{environment}"
            )
        if not _HUB_PREFIX_RE.fullmatch(prefix):
            raise ValueError("Invalid Context Hub skill repository prefix")
        return f"-/{prefix}" if owner is None else f"-/{prefix}-user-{owner}"

    @staticmethod
    def split_skill_file(content: str) -> tuple[dict[object, object], str]:
        """A SKILL.md's frontmatter and its instructions.

        Raises:
            ValueError: The file has no frontmatter, or it is not a mapping.
            yaml.YAMLError: The frontmatter is not valid YAML.
        """
        parts = re.split(r"(?m)^---[ \t]*$", content.replace("\r\n", "\n"), maxsplit=2)
        if len(parts) != 3 or parts[0]:
            raise ValueError("Missing frontmatter")
        metadata = yaml.safe_load(parts[1])
        if not isinstance(metadata, dict):
            raise ValueError("Frontmatter must be a mapping")
        return metadata, parts[2].strip()

    async def get(self, name: str) -> dict[str, JsonValue] | None:
        name = SkillCreate(name=name, description="valid").name
        # The file's exact text, which ``save`` hands back as the edit's match: ``aread``
        # normalizes line endings, so a file saved with CRLF would never match.
        [download] = await self.backend.adownload_files([f"/{name}/SKILL.md"])
        if download.error == "file_not_found":
            return None
        if download.error or download.content is None:
            raise HTTPException(503, "Cannot read skills Hub")
        try:
            content = download.content.decode("utf-8")
            metadata, instructions = self.split_skill_file(content)
            if metadata.get("name") != name:
                raise ValueError("Skill name must match its folder")
            description = metadata.get("description")
            if not isinstance(description, str):
                raise ValueError("Skill description must be text")
            body = SkillCreate(name=name, description=description, instructions=instructions)
        except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
            raise HTTPException(409, f"Invalid skill file: {name}/SKILL.md") from exc
        return body.file_payload(content)

    async def listed(self) -> list[dict[str, JsonValue]]:
        listing = await self.backend.als("/")
        if listing.error:
            raise HTTPException(503, "Cannot list skills Hub")
        found = []
        for entry in sorted(listing.entries or [], key=lambda entry: entry["path"]):
            name = entry["path"].strip("/")
            if entry.get("is_dir") and _SKILL_NAME_RE.fullmatch(name):
                try:
                    skill = await self.get(name)
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                    # A folder Robin didn't write, as in a repository someone made by hand,
                    # is fixed in LangSmith rather than hiding every other skill.
                    logger.warning("Skipping invalid skill file", extra={"skill": name})
                    continue
                if skill:
                    found.append(skill)
        return found

    @property
    def read_only(self) -> bool:
        return (
            self.owner is None
            and ENV.ROBIN_ORG_SKILLS_HUB_PREFIX.optional() is not None
            and (ENV.OPENSWE_ENV.optional() or "").strip().lower() not in {"production", "prod"}
        )

    def require_write_access(self) -> None:
        if self.read_only:
            raise HTTPException(403, "Shared organization skills can only be edited in production")

    async def save(
        self, body: SkillCreate, *, create: bool, files: SkillFiles | None = None
    ) -> dict[str, JsonValue]:
        self.require_write_access()
        old = await self.get(body.name)
        if (old is None) != create:
            raise HTTPException(
                409 if create else 404, "Skill already exists" if create else "Skill not found"
            )
        # Robin writes only `name` and `description`, so an edit would delete any other field,
        # such as the Agent Skills spec's optional `license`, `compatibility`, `metadata` and
        # `allowed-tools`. ``get`` has already read this frontmatter, so it parses.
        if old is not None and set(self.split_skill_file(str(old["content"]))[0]) - {
            "name",
            "description",
        }:
            raise HTTPException(
                409, "This skill's SKILL.md has fields Robin can't edit; edit it in LangSmith"
            )
        if create and self.owner is None and len(await self.listed()) >= MAX_ORGANIZATION_SKILLS:
            raise HTTPException(409, "Skill limit reached")
        # Files under a folder with no SKILL.md, such as those of a create that failed before
        # writing it, belong to no skill and must not become the new one's.
        if (
            create
            and (await self.backend.als(f"/{body.name}")).entries
            and (await self.backend.adelete(f"/{body.name}")).error
        ):
            raise HTTPException(409, "Cannot save skill; reload and retry")
        # Files go first so a rejected file leaves the skill's instructions unchanged.
        if files and files.files:
            uploads = [(f"/{body.name}/{p}", text.encode()) for p, text in files.files.items()]
            if any(result.error for result in await self.backend.aupload_files(uploads)):
                raise HTTPException(409, "Cannot save skill files; reload and retry")
        path, content = f"/{body.name}/SKILL.md", body.content()
        result = (
            await self.backend.awrite(path, content)
            if old is None
            else await self.backend.aedit(path, str(old["content"]), content)
        )
        if result.error:
            raise HTTPException(409, "Cannot save skill; reload and retry")
        return body.file_payload(content)

    async def delete(self, name: str) -> None:
        self.require_write_access()
        existing = await self.get(name)
        if existing is None:
            raise HTTPException(404, "Skill not found")
        if (await self.backend.adelete(f"/{existing['name']}")).error:
            raise HTTPException(409, "Cannot delete skill; reload and retry")

    @staticmethod
    async def person(login: str, user: User | None = None) -> UUID:
        user = user or (
            await User.get(UUID(login.removeprefix("user:")))
            if login.startswith("user:")
            else await User.for_login("github", login)
        )
        if user is None:
            raise HTTPException(409, "No Robin user record for this login yet")
        return user.id


async def list_skills(
    login: str,
    *,
    limit: int,
    offset: int,
    user: User | None = None,
) -> dict[str, JsonValue]:
    async with HubSkills.open(await HubSkills.person(login, user)) as skills:
        found = await skills.listed()
    return {
        "items": list[JsonValue](found[offset : offset + limit]),
        "next_offset": offset + limit if len(found) > offset + limit else None,
    }


async def create_skill(
    login: str, body: SkillCreate, *, user: User | None = None
) -> dict[str, JsonValue]:
    async with HubSkills.open(await HubSkills.person(login, user)) as skills:
        return await skills.save(body, create=True)


async def update_skill(
    login: str,
    name: str,
    body: SkillUpdate,
    *,
    user: User | None = None,
) -> dict[str, JsonValue]:
    async with HubSkills.open(await HubSkills.person(login, user)) as skills:
        return await skills.save(SkillCreate(name=name, **body.model_dump()), create=False)


async def delete_skill(login: str, name: str, *, user: User | None = None) -> None:
    async with HubSkills.open(await HubSkills.person(login, user)) as skills:
        await skills.delete(name)
