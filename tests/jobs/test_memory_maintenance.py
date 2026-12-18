from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langsmith.schemas import AgentContext, AgentEntry, Entry, FileEntry, SkillEntry
from langsmith.utils import LangSmithConflictError

from openswe import memory_maintenance
from openswe.memory_maintenance import AGENTS_MD, Outcome

_BEFORE = "Shared conventions and alert details"
_TOPIC = "memories/agent/alerts.md"
_AFTER = "For alerts see /memories/agent/alerts.md"
_HEAD = "abc123def456"


class _Hub:
    """The MDA deployment's Context Hub repository, as the LangSmith client shows it."""

    def __init__(
        self, content: str | None, *, topics: dict[str, Entry] | None = None, conflict: bool = False
    ) -> None:
        self.content = content
        self.conflict = conflict
        self.topics = topics or {}
        self.kwargs: dict[str, Any] = {}
        self.pulled: list[str] = []
        self.pushed: list[dict[str, Any]] = []
        self.closed = False

    def __call__(self, **kwargs: Any) -> _Hub:
        self.kwargs = kwargs
        return self

    async def pull_agent(self, identifier: str) -> AgentContext:
        self.pulled.append(identifier)
        files = {} if self.content is None else {AGENTS_MD: FileEntry(content=self.content)}
        return AgentContext(commit_id=uuid4(), commit_hash=_HEAD, files={**files, **self.topics})

    async def push_agent(self, identifier: str, *, files: Any, parent_commit: str) -> str:
        self.pushed.append({"repo": identifier, "files": files, "parent_commit": parent_commit})
        if self.conflict:
            raise LangSmithConflictError("The parent commit is no longer the latest")
        return f"https://smith.langchain.com/hub/{identifier}/new"

    async def aclose(self) -> None:
        self.closed = True


class _Model(GenericFakeChatModel):
    def bind_tools(self, *_args: object, **_kwargs: object) -> _Model:
        return self

    @classmethod
    def edits(cls, hot: str, topic: str = _TOPIC) -> _Model:
        return cls(
            messages=iter(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "write_file",
                                "args": {"file_path": "/" + topic, "content": "Alert details"},
                                "id": "topic",
                            }
                        ],
                    ),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "edit_file",
                                "args": {
                                    "file_path": "/" + AGENTS_MD,
                                    "old_string": _BEFORE,
                                    "new_string": hot,
                                },
                                "id": "hot",
                            }
                        ],
                    ),
                    "Done",
                ]
            )
        )


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("ROBIN_MEMORY_HUB_REPO", "open-swe-mda-test")
    monkeypatch.setenv("MDA_RUNTIME_API_KEY", "lsv2_test")
    workspace = str(uuid4())
    monkeypatch.setenv("MDA_WORKSPACE_ID", workspace)
    return workspace


@pytest.mark.parametrize(
    ("mode", "conflict", "outcome"),
    [("edit", False, "saved"), ("edit", True, "conflict"), ("propose", False, "proposed")],
)
async def test_curate_shared_files_in_one_commit(
    monkeypatch: pytest.MonkeyPatch,
    workspace: str,
    mode: memory_maintenance.Mode,
    conflict: bool,
    outcome: Outcome,
) -> None:
    hub = _Hub(_BEFORE, conflict=conflict)
    monkeypatch.setattr(memory_maintenance, "AsyncClient", hub)
    monkeypatch.setattr(memory_maintenance, "make_model", lambda *a, **kw: _Model.edits(_AFTER))
    assert await memory_maintenance.maintain(mode) == outcome
    assert hub.closed and hub.kwargs["workspace_id"] == workspace
    assert hub.pushed == (
        []
        if mode == "propose"
        else [
            {
                "repo": "open-swe-mda-test",
                "files": {
                    AGENTS_MD: FileEntry(content=_AFTER),
                    _TOPIC: FileEntry(content="Alert details"),
                },
                "parent_commit": _HEAD,
            }
        ]
    )


@pytest.mark.parametrize(
    ("hot", "topic"),
    [
        ("x" * 2801, _TOPIC),
        (_AFTER, "memories/user/private.md"),
        (_AFTER, "memories/agent/linked.md"),
        (_AFTER, "memories/agent/shared/existing.md"),
        (_AFTER, "memories/agent/skill/nested/new.md"),
    ],
)
async def test_rejects_the_entire_unsafe_change(
    monkeypatch: pytest.MonkeyPatch, workspace: str, hot: str, topic: str
) -> None:
    hub = _Hub(
        _BEFORE,
        topics={
            "memories/agent/linked.md": AgentEntry(repo_handle="linked"),
            "memories/agent/shared": AgentEntry(repo_handle="shared"),
            "memories/agent/shared/existing.md": FileEntry(content="Linked content"),
            "memories/agent/skill": SkillEntry(repo_handle="skill"),
        },
    )
    monkeypatch.setattr(memory_maintenance, "AsyncClient", hub)
    monkeypatch.setattr(memory_maintenance, "make_model", lambda *a, **kw: _Model.edits(hot, topic))
    assert await memory_maintenance.maintain("edit") == "rejected"
    assert not hub.pushed


async def test_a_model_failure_fails_the_job_without_touching_the_file(
    monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    hub = _Hub(_BEFORE)
    monkeypatch.setattr(memory_maintenance, "AsyncClient", hub)
    monkeypatch.setattr(memory_maintenance, "make_model", Mock(side_effect=TimeoutError))
    with pytest.raises(TimeoutError):
        await memory_maintenance.maintain("edit")

    assert hub.pushed == [] and hub.closed


@pytest.mark.parametrize(
    ("mode", "repo", "content", "outcome"),
    [
        ("off", "open-swe-mda-test", _BEFORE, "off"),
        ("edit", None, _BEFORE, "unconfigured"),
        ("edit", "open-swe-mda-test", None, "missing"),
        ("edit", "open-swe-mda-test", "\n", "missing"),
    ],
)
async def test_nothing_is_asked_without_a_mode_a_repository_and_a_file(
    monkeypatch: pytest.MonkeyPatch,
    workspace: str,
    mode: memory_maintenance.Mode,
    repo: str | None,
    content: str | None,
    outcome: Outcome,
) -> None:
    if repo is None:
        monkeypatch.delenv("ROBIN_MEMORY_HUB_REPO")
    hub = _Hub(content)
    monkeypatch.setattr(memory_maintenance, "AsyncClient", hub)

    assert await memory_maintenance.maintain(mode) == outcome

    assert hub.pushed == []
    assert hub.pulled == (["open-swe-mda-test"] if outcome == "missing" else [])


@pytest.mark.parametrize(
    ("value", "mode"),
    [(None, "off"), ("", "off"), ("EDIT", "edit"), (" propose ", "propose"), ("yes", "off")],
)
def test_the_mode_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str | None, mode: memory_maintenance.Mode
) -> None:
    if value is None:
        monkeypatch.delenv("ROBIN_MEMORY_MAINTENANCE", raising=False)
    else:
        monkeypatch.setenv("ROBIN_MEMORY_MAINTENANCE", value)

    assert memory_maintenance.mode() == mode
