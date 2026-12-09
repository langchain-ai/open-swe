"""What a run may read and save of memory, checked on every file tool call.

A person's own layer is theirs alone: MDA only mounts it for them. Robin's layer is saved only
from a public channel, so nothing said in a DM, private channel or group DM reaches everyone.
Where outsiders may see the conversation, memory isn't read or saved at all. Nothing is
deleted.
"""

import posixpath
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from runtime_api.catalog import MemoryScope

from rt.auto_review import PATH_ARGUMENTS
from rt.prompts import prompt

_MEMORY: Final = "/memories"
_AGENT: Final = "/memories/agent"
_USER: Final = "/memories/user"
_WRITES: Final = frozenset({"write_file", "edit_file"})
_SEARCHES: Final = frozenset({"grep", "glob"})

# ``outsiders``: the conversation may be seen outside the company. ``delete``: a delete.
# ``elsewhere``: a save outside the two memories. ``public``: a save to Robin's memory from
# anywhere but a public channel.
RefusalKind = Literal["outsiders", "delete", "elsewhere", "public"]


@dataclass(frozen=True)
class Refusal:
    """Why a memory call may not run."""

    kind: RefusalKind
    path: str

    @property
    def message(self) -> str:
        """The refusal, worded for the model."""
        return prompt("memory/refusal", kind=self.kind, path=self.path)


class MemoryPolicy:
    """The memory calls a run with ``scope`` may make."""

    def __init__(self, scope: MemoryScope | None) -> None:
        # A run the backend gave no scope uses no memory.
        self._scope = scope or MemoryScope(thread="external")

    @staticmethod
    def path(name: str, arguments: Mapping[str, object]) -> str | None:
        """The path ``name``'s call acts on, rooted at ``/`` the way the file tools resolve it."""
        path = arguments.get(PATH_ARGUMENTS.get(name, ""))
        if not isinstance(path, str) or not path.strip():
            return None
        return posixpath.normpath("/" + path.strip().lstrip("/"))

    @staticmethod
    def _is_memory_path(path: str) -> bool:
        return path == _MEMORY or path.startswith(_MEMORY + "/")

    def trace_metadata(
        self, name: str, arguments: Mapping[str, object], refusal: Refusal | None
    ) -> dict[str, str] | None:
        """The memory fields of a call ``refusal`` answers, for the trace, or None when it
        neither names a memory path nor is refused."""
        path = refusal.path if refusal else self.path(name, arguments)
        if path is None or (refusal is None and not self._is_memory_path(path)):
            return None
        layer = path.removeprefix(_MEMORY + "/").partition("/")[0]
        return {
            "memory_op": name,
            "memory_layer": layer if layer in ("agent", "user") else "other",
            "memory_scope": self._scope.thread,
            "memory_outcome": "refused" if refusal else "allowed",
            **({"memory_refusal": refusal.kind} if refusal else {}),
        }

    def refusal(self, name: str, arguments: Mapping[str, object]) -> Refusal | None:
        """Why the call may not run, or None when it may."""
        path = self.path(name, arguments)
        if name in _SEARCHES and path in (None, "/"):
            path = _MEMORY
        if path is None or not self._is_memory_path(path):
            return None
        if self._scope.thread == "external":
            return Refusal("outsiders", path)
        if name == "delete":
            return Refusal("delete", path)
        if name not in _WRITES:
            return None
        if path.startswith(_USER + "/"):
            return None
        if not path.startswith(_AGENT + "/"):
            return Refusal("elsewhere", path)
        return None if self._scope.thread == "public" else Refusal("public", path)
