"""Read repository-owned team reviewer definitions without executing them."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from runtime_api.team_review import TeamReviewModel
from yaml.tokens import AliasToken, AnchorToken

from openswe.github.http import DirectoryEntry, RepoClient

TEAM_AGENTS_DIR = ".robin/review-agents"
_MAX_AGENTS = 16
_MAX_INSTRUCTION_FILES = 16
_MAX_REFERENCE_DIRECTORIES = 32
_MAX_MANIFEST_BYTES = 8_192
_MAX_INSTRUCTION_BYTES = 32_768
_MAX_REGISTRY_BYTES = 512_000
_AGENT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")

Glob = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


Owner = Annotated[
    str,
    StringConstraints(
        max_length=140,
        pattern=r"^@[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:_[A-Za-z0-9]{3,8}|/[A-Za-z0-9_][A-Za-z0-9_-]*)?$",
    ),
]


class TeamAgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    owners: list[Owner] = Field(min_length=1, max_length=32)
    paths: list[Glob] = Field(min_length=1, max_length=128)
    exclude: list[Glob] = Field(default_factory=list, max_length=128)
    instructions_from: list[Glob] = Field(default_factory=list, max_length=_MAX_INSTRUCTION_FILES)
    context_from: list[Glob] = Field(default_factory=list, max_length=_MAX_INSTRUCTION_FILES)
    mode: Literal["inactive", "shadow", "active"]
    triage: str | None = Field(default=None, max_length=4096)
    model: TeamReviewModel | None = None

    @model_validator(mode="after")
    def require_shadow_model(self) -> TeamAgentConfig:
        if self.mode == "shadow" and self.model is None:
            raise ValueError("shadow mode requires a pinned model")
        return self

    @field_validator("owners")
    @classmethod
    def validate_owner_lengths(cls, owners: list[str]) -> list[str]:
        if any("/" not in owner and len(owner) > 40 for owner in owners):
            raise ValueError("GitHub usernames support at most 39 characters")
        return owners

    @field_validator("instructions_from", "context_from")
    @classmethod
    def validate_markdown_paths(cls, paths: list[str]) -> list[str]:
        for path in paths:
            RepoClient.inside(path.removesuffix("/"))
            if not path.endswith((".md", "/")) or any(
                c in ":%*?[]" or not c.isprintable() for c in path
            ):
                raise ValueError(
                    "expected a repository-relative .md file or a directory ending in /"
                )
        return paths

    def matches(self, changed_paths: Sequence[str]) -> bool:
        return self.mode != "inactive" and any(
            self.includes(path) and not self.excludes(path) for path in changed_paths
        )

    def includes(self, path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in self.paths)

    def excludes(self, path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in self.exclude)

    @classmethod
    def parse_yaml(cls, text: str) -> TeamAgentConfig:
        if any(isinstance(token, (AliasToken, AnchorToken)) for token in yaml.scan(text)):
            raise ValueError("YAML aliases and anchors are not supported")
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("expected a YAML mapping")
        keys = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
        if len(set(keys)) != len(node.value):
            raise ValueError("expected unique scalar keys")
        try:
            data = yaml.safe_load(text)
        except (AttributeError, IndexError, KeyError, OverflowError, TypeError) as exc:
            raise ValueError("Invalid YAML scalar value") from exc
        return cls.model_validate(data)


@dataclass(frozen=True)
class TeamAgent:
    name: str
    config: TeamAgentConfig
    instructions: tuple[tuple[str, str], ...]
    context: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TeamAgentRegistry:
    sha: str
    agents: tuple[TeamAgent, ...] = ()
    errors: tuple[str, ...] = ()

    @staticmethod
    def contains_path(path: str) -> bool:
        return path == TEAM_AGENTS_DIR or path.startswith(f"{TEAM_AGENTS_DIR}/")

    def matching(self, changed_paths: Sequence[str]) -> tuple[TeamAgent, ...]:
        """Select eligible agents by path, before optional model triage."""
        return tuple(agent for agent in self.agents if agent.config.matches(changed_paths))

    @classmethod
    async def from_default_branch(cls, repo: RepoClient) -> TeamAgentRegistry:
        """Discover definitions pinned to the repository's default branch commit."""
        return await cls._read(repo, None)

    @classmethod
    async def from_commit(cls, repo: RepoClient, sha: str) -> TeamAgentRegistry:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Expected a full team agent definition SHA")
        registry = await cls._read(repo, sha)
        if registry.sha != sha:
            raise ValueError("Team agent definition SHA did not match the requested commit")
        return registry

    @classmethod
    async def references_changed(
        cls, repo: RepoClient, base_sha: str, changed: Sequence[str]
    ) -> bool:
        markdown = {path for path in changed if path.endswith(".md")}
        if not markdown:
            return False
        parents = {path.rpartition("/")[0] + "/" for path in markdown}
        registry = await cls._read(repo, base_sha, resolve_references=False)
        return any(
            reference in markdown or reference in parents
            for agent in registry.agents
            for reference in (*agent.config.instructions_from, *agent.config.context_from)
        )

    @classmethod
    async def proposed_errors(cls, repo: RepoClient, head_sha: str) -> tuple[str, ...]:
        """Validate proposed configuration without returning executable definitions."""
        return (await cls._read(repo, head_sha)).errors

    @classmethod
    async def _read(
        cls, repo: RepoClient, ref: str | None, *, resolve_references: bool = True
    ) -> TeamAgentRegistry:
        snapshot = await repo.directory_snapshot(TEAM_AGENTS_DIR, ref)
        root = snapshot.file
        if root is None:
            return cls(snapshot.oid)
        entries = root.object.entries if root.mode == 0o040000 and root.object is not None else None
        if entries is None:
            return cls(snapshot.oid, errors=(f"`{TEAM_AGENTS_DIR}` must be a directory.",))
        folders = [entry for entry in entries if entry.mode == 0o040000]
        if len(folders) > _MAX_AGENTS:
            return cls(
                snapshot.oid,
                errors=(f"`{TEAM_AGENTS_DIR}` supports at most {_MAX_AGENTS} agents.",),
            )
        errors: list[str] = []
        candidates: list[tuple[str, list[str]]] = []
        total_bytes = 0
        for folder in sorted(folders, key=lambda entry: entry.name):
            if (
                not _AGENT_NAME.fullmatch(folder.name)
                or folder.object is None
                or folder.object.entries is None
            ):
                errors.append(f"`{TEAM_AGENTS_DIR}` contains an invalid agent directory.")
                continue
            prefix = f"{TEAM_AGENTS_DIR}/{folder.name}"
            files = {entry.name: entry for entry in folder.object.entries}
            instruction_names = sorted(
                (
                    name
                    for name, entry in files.items()
                    if name.endswith(".md") and entry.mode != 0o040000
                ),
                key=lambda name: (name != "INSTRUCTIONS.md", name),
            )
            names = ["agent.yaml", *instruction_names]
            if (
                "INSTRUCTIONS.md" not in instruction_names
                or len(instruction_names) > _MAX_INSTRUCTION_FILES
            ):
                errors.append(
                    f"`{prefix}` needs INSTRUCTIONS.md and at most {_MAX_INSTRUCTION_FILES} Markdown files."
                )
                continue
            sizes = [
                cls._text_size(
                    files.get(name),
                    _MAX_MANIFEST_BYTES if name == "agent.yaml" else _MAX_INSTRUCTION_BYTES,
                )
                for name in names
            ]
            if any(size is None for size in sizes):
                errors.append(
                    f"`{prefix}` needs a readable agent.yaml and regular, size-limited text instructions."
                )
                continue
            total_bytes += sum(size for size in sizes if size is not None)
            candidates.append((folder.name, [f"{prefix}/{name}" for name in names]))
        if total_bytes > _MAX_REGISTRY_BYTES:
            return cls(
                snapshot.oid, errors=(f"`{TEAM_AGENTS_DIR}` exceeds the registry size limit.",)
            )
        if not candidates:
            return cls(snapshot.oid, errors=tuple(errors))
        contents = await repo.read_files(
            [path for _, paths in candidates for path in paths], snapshot.oid
        )
        agents: list[TeamAgent] = []
        for name, (manifest, *instructions) in candidates:
            prefix = f"{TEAM_AGENTS_DIR}/{name}"
            if not all(contents.get(path, "").strip() for path in (manifest, *instructions)):
                errors.append(f"`{prefix}` has a missing, unreadable or empty configuration file.")
                continue
            try:
                config = TeamAgentConfig.parse_yaml(contents[manifest])
            except (ValueError, yaml.YAMLError, RecursionError) as exc:
                fields = (
                    ", ".join(
                        field
                        for field in TeamAgentConfig.model_fields
                        if any(error["loc"][:1] == (field,) for error in exc.errors())
                    )
                    if isinstance(exc, ValidationError)
                    else ""
                )
                detail = f" Check: {fields}." if fields else ""
                errors.append(
                    f"`{prefix}/agent.yaml` is not a valid team review agent manifest.{detail}"
                )
                continue
            agents.append(
                TeamAgent(name, config, tuple((path, contents[path]) for path in instructions))
            )
        if not resolve_references:
            return cls(snapshot.oid, tuple(agents), tuple(errors))
        return await cls._with_references(repo, snapshot.oid, agents, errors, total_bytes)

    @classmethod
    async def _with_references(
        cls,
        repo: RepoClient,
        sha: str,
        agents: Sequence[TeamAgent],
        errors: list[str],
        total_bytes: int,
    ) -> TeamAgentRegistry:
        directories = list(
            dict.fromkeys(
                path.rpartition("/")[0]
                for agent in agents
                for path in (*agent.config.instructions_from, *agent.config.context_from)
            )
        )
        if not directories:
            return cls(sha, tuple(agents), tuple(errors))
        if len(directories) > _MAX_REFERENCE_DIRECTORIES:
            return cls(
                sha, errors=(*errors, "Team reviewer references exceed the directory limit.")
            )
        listings = {
            path: {entry.name: entry for entry in entries}
            for path, entries in (await repo.directory_listings(directories, sha)).items()
        }
        selections: list[tuple[TeamAgent, tuple[str, ...], tuple[str, ...]]] = []
        for agent in agents:
            try:
                instructions = cls._markdown_references(agent.config.instructions_from, listings)
                context = cls._markdown_references(agent.config.context_from, listings)
                local = dict(agent.instructions)
                instructions = {
                    path: size for path, size in instructions.items() if path not in local
                }
                if context.keys() & (local.keys() | instructions.keys()):
                    raise ValueError("the same Markdown cannot be both instructions and context")
                if len(local) + len(instructions) + len(context) > _MAX_INSTRUCTION_FILES:
                    raise ValueError("too many Markdown files after expanding references")
            except ValueError as invalid:
                errors.append(f"Team reviewer {agent.name}: {invalid}.")
                continue
            total_bytes += sum(instructions.values()) + sum(context.values())
            selections.append((agent, tuple(instructions), tuple(context)))
        if total_bytes > _MAX_REGISTRY_BYTES:
            return cls(
                sha, errors=(*errors, "Team reviewer references exceed the registry size limit.")
            )
        paths = list(
            dict.fromkeys(
                path
                for _, instructions, context in selections
                for path in (*instructions, *context)
            )
        )
        referenced = await repo.read_files(paths, sha) if paths else {}
        resolved: list[TeamAgent] = []
        for agent, instructions, context in selections:
            if any(not referenced.get(path, "").strip() for path in (*instructions, *context)):
                errors.append(
                    f"Team reviewer {agent.name} has missing, unreadable or empty referenced Markdown."
                )
                continue
            resolved.append(
                TeamAgent(
                    agent.name,
                    agent.config,
                    (*agent.instructions, *((path, referenced[path]) for path in instructions)),
                    tuple((path, referenced[path]) for path in context),
                )
            )
        return cls(sha, tuple(resolved), tuple(errors))

    @classmethod
    def _markdown_references(
        cls, paths: Sequence[str], listings: Mapping[str, Mapping[str, DirectoryEntry]]
    ) -> dict[str, int]:
        found: dict[str, int] = {}
        for path in paths:
            directory, _, file = path.rpartition("/")
            entries = listings.get(directory, {})
            names = (
                [file]
                if file
                else sorted(
                    name
                    for name, entry in entries.items()
                    if name.endswith(".md") and entry.mode != 0o040000
                )
            )
            if not names:
                raise ValueError(f"no Markdown files found in {path}")
            for name in names:
                if (size := cls._text_size(entries.get(name), _MAX_INSTRUCTION_BYTES)) is None:
                    raise ValueError(f"{path} must reference regular, size-limited Markdown")
                found[f"{directory}/{name}" if directory else name] = size
                if len(found) > _MAX_INSTRUCTION_FILES:
                    raise ValueError("too many Markdown files after expanding references")
        return found

    @staticmethod
    def _text_size(entry: DirectoryEntry | None, limit: int) -> int | None:
        if (
            entry is None
            or entry.mode not in (0o100644, 0o100755)
            or entry.object is None
            or entry.object.isBinary is not False
        ):
            return None
        size = entry.object.byteSize
        return size if size is not None and 0 < size <= limit else None
