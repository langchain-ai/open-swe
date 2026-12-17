"""The repository's own instructions in a reviewer thread's system prompt, kept as first read.

A review reads the root and scoped AGENTS.md files and the review skills from the pull
request's base branch, which moves while the pull request is open. Putting each run's
fresh read into the system prompt would change it under the conversation, and the
provider would write the whole cached conversation again. A thread instead keeps the
version its prompt was rendered with, and each later run hands the model every file
that changed since as a ``run`` context block after the conversation.
"""

import hashlib
import json
import posixpath
import re
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import ClassVar, Final, Self

from langchain_core.messages import HumanMessage
from runtime_api.provenance import Provenance

from openswe.input_messages import dynamic_context_hash, run_context, visible_dynamic_context_hashes
from openswe.prompt import SystemPrompt
from openswe.prompts import prompt

ROOT_AGENTS_MD: Final = "AGENTS.md"
REVIEW_SKILLS: Final = "review-skills"
# What XML 1.0 forbids even in CDATA: a block holding it cannot be parsed, so it would
# never count as seen and would be added again on every run.
_NOT_XML: Final = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")


@dataclass(frozen=True)
class RepoInstructions:
    """What one run read of the repository's instructions.

    ``None`` is a read that did not happen or failed, so it says nothing of what the
    repository holds; a read that found nothing is empty (``{}``, ``""``).
    """

    agents_md: str | None = None
    # By path. Incomplete when the read covered only part of what the pull request changes:
    # a file it lacks may still apply.
    scoped: Mapping[str, str] | None = None
    scoped_complete: bool = True
    skills: str | None = None
    # A skills list that some sources failed to load is shown, but not compared or kept.
    skills_complete: bool = True

    @classmethod
    def placeholder(cls) -> Self:
        """Every instruction, as text that never changes: a prompt rendered with it varies
        only with its templates and the settings each run reads fresh."""
        return cls(agents_md="\0", scoped={"\0/AGENTS.md": "\0"}, skills="\0")

    def sections(self) -> dict[str, str]:
        """Each instruction read in full, by the path it came from."""
        return {
            **({ROOT_AGENTS_MD: self.agents_md} if self.agents_md else {}),
            **(self.scoped or {}),
            **({REVIEW_SKILLS: self.skills} if self.skills and self.skills_complete else {}),
        }

    def digests(self) -> dict[str, str]:
        return {
            name: hashlib.sha256(text.encode()).hexdigest()
            for name, text in self.sections().items()
        }

    def gone(self, section: str) -> bool:
        """Whether this read shows ``section`` no longer applies, rather than not reading it."""
        if section == ROOT_AGENTS_MD:
            return self.agents_md == ""
        if section == REVIEW_SKILLS:
            return self.skills == ""
        return self.scoped is not None and self.scoped_complete and section not in self.scoped

    def update(self, section: str) -> str:
        """``section`` as it now reads, for a model whose system prompt may hold another."""
        skills = section == REVIEW_SKILLS
        content = self.sections().get(section)
        return prompt(
            "reviewer/repo-instructions-update",
            skills=skills,
            root=section == ROOT_AGENTS_MD,
            path=section,
            scope="" if skills else posixpath.dirname(section),
            content=None if content is None else _NOT_XML.sub("", content),
        )


@dataclass(frozen=True)
class InstructionsPin:
    """What a reviewer thread's system prompt was rendered with.

    ``signature`` hashes the prompt rendered with ``RepoInstructions.placeholder()``: its
    templates and the settings each run reads fresh, such as the approval policy. A run
    whose signature differs renders the prompt again, since it changes anyway, as does
    one whose kept prompt is not the one ``prompt`` hashes, which a replica without the
    pin wrote. ``pinned`` hashes each instruction the prompt holds; ``told`` names those
    a context block has replaced since, which stay told after the prompt is rendered again.
    """

    signature: str
    prompt: str
    pinned: Mapping[str, str]
    told: frozenset[str] = field(default_factory=frozenset)

    STATE_KEY: ClassVar[str] = "review_instructions_pin"

    @classmethod
    def for_run(
        cls,
        state: Mapping[str, object],
        fresh: RepoInstructions,
        render: Callable[[RepoInstructions], SystemPrompt],
    ) -> tuple[list[HumanMessage], dict[str, object]]:
        """The blocks that bring the model up to ``fresh``, and the state holding the
        thread's system prompt for this run and its pin."""
        signature = cls._hash(render(RepoInstructions.placeholder()).state())
        pin = cls.from_state(state)
        kept = SystemPrompt.from_state(state)
        if (
            pin is not None
            and kept is not None
            and pin.signature == signature
            and pin.prompt == cls._hash(kept.state())
        ):
            system_prompt = kept
        else:
            system_prompt = render(fresh)
            pin = cls(
                signature=signature,
                prompt=cls._hash(system_prompt.state()),
                pinned=fresh.digests(),
                told=pin.told if pin is not None else frozenset(),
            )
        messages, pin = pin.updates(fresh, visible_dynamic_context_hashes(state))
        return messages, {cls.STATE_KEY: pin.state(), **system_prompt.state()}

    @staticmethod
    def _hash(prompt_state: Mapping[str, object]) -> str:
        return hashlib.sha256(json.dumps(prompt_state, sort_keys=True).encode()).hexdigest()

    @classmethod
    def from_state(cls, state: Mapping[str, object]) -> Self | None:
        raw = state.get(cls.STATE_KEY)
        if not isinstance(raw, Mapping):
            return None
        signature, kept, pinned, told = (
            raw.get(k) for k in ("signature", "prompt", "pinned", "told")
        )
        if not (
            isinstance(signature, str)
            and isinstance(kept, str)
            and isinstance(pinned, Mapping)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in pinned.items())
            and isinstance(told, list)
            and all(isinstance(name, str) for name in told)
        ):
            return None
        return cls(signature=signature, prompt=kept, pinned=dict(pinned), told=frozenset(told))

    def state(self) -> dict[str, object]:
        return {
            "signature": self.signature,
            "prompt": self.prompt,
            "pinned": dict(self.pinned),
            "told": sorted(self.told),
        }

    def updates(
        self, fresh: RepoInstructions, visible: Collection[str]
    ) -> tuple[list[HumanMessage], Self]:
        """A block for each instruction the model does not see as ``fresh`` read it, and
        the pin once they are added.

        An instruction ``fresh`` did not read keeps whatever the model last saw: a failed
        read is not a removal.
        """
        digests = fresh.digests()
        told = (
            self.told
            | {name for name, digest in digests.items() if self.pinned.get(name) != digest}
            | {name for name in self.pinned.keys() | self.told if fresh.gone(name)}
        )
        messages: list[HumanMessage] = []
        for name in sorted(told):
            if name not in digests and not fresh.gone(name):
                continue
            block = run_context(f"review-instructions:{name}", fresh.update(name))
            if dynamic_context_hash(block) in visible:
                continue
            messages.append(
                HumanMessage(
                    content=block,
                    id=f"review-instructions:{uuid.uuid4()}",
                    additional_kwargs=Provenance(
                        kind="context", sender=f"run:review-instructions:{name}"
                    ).stamp(),
                )
            )
        return messages, replace(self, told=told)
