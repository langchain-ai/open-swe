import logging
from typing import Any
from uuid import uuid4

import pytest
from langsmith.schemas import AgentContext, FileEntry
from langsmith.utils import LangSmithConflictError

from openswe import memory_maintenance
from openswe.memory_maintenance import AGENTS_MD, Cleaned, Outcome

_BEFORE = (
    "# Conventions\n\n"
    '- "push p" means prod.\n'
    '- "push p" means production.\n'
    "- 2026-03-01 09:12 UTC: the deploy failed and was retried.\n"
)
_AFTER = '# Conventions\n\n- "push p" means prod.\n'
_HEAD = "abc123def456"


class _Hub:
    """The MDA deployment's Context Hub repository, as the LangSmith client shows it."""

    def __init__(self, content: str | None, *, conflict: bool = False) -> None:
        self.content = content
        self.conflict = conflict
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
        return AgentContext(commit_id=uuid4(), commit_hash=_HEAD, files=files)

    async def push_agent(self, identifier: str, *, files: Any, parent_commit: str) -> str:
        self.pushed.append({"repo": identifier, "files": files, "parent_commit": parent_commit})
        if self.conflict:
            raise LangSmithConflictError("The parent commit is no longer the latest")
        return f"https://smith.langchain.com/hub/{identifier}/new"

    async def aclose(self) -> None:
        self.closed = True


class _Model:
    def __init__(self, answer: Cleaned | Exception) -> None:
        self.answer = answer
        self.asked: list[Any] = []

    def built(self, *_args: Any, **_kwargs: Any) -> _Model:
        return self

    def with_structured_output(self, _schema: Any) -> _Model:
        return self

    async def ainvoke(self, messages: Any, *, config: Any) -> Cleaned:
        self.asked.append(messages)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("ROBIN_MEMORY_HUB_REPO", "open-swe-mda-test")
    monkeypatch.setenv("MDA_RUNTIME_API_KEY", "lsv2_test")
    workspace = str(uuid4())
    monkeypatch.setenv("MDA_WORKSPACE_ID", workspace)
    return workspace


def _wire(monkeypatch: pytest.MonkeyPatch, hub: _Hub, model: _Model) -> None:
    monkeypatch.setattr(memory_maintenance, "AsyncClient", hub)
    monkeypatch.setattr(memory_maintenance, "make_model", model.built)


async def test_edit_mode_saves_the_cleanup_as_a_commit_on_the_version_it_read(
    monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    hub, model = _Hub(_BEFORE), _Model(Cleaned(content=_AFTER, summary="Merged a duplicate."))
    _wire(monkeypatch, hub, model)

    assert await memory_maintenance.maintain("edit") == "saved"

    assert hub.kwargs["api_key"] == "lsv2_test" and hub.kwargs["workspace_id"] == workspace
    assert hub.pulled == ["open-swe-mda-test"]
    assert hub.pushed == [
        {
            "repo": "open-swe-mda-test",
            "files": {AGENTS_MD: FileEntry(content=_AFTER)},
            "parent_commit": _HEAD,
        }
    ]
    [[system, human]] = model.asked
    assert "AGENTS.md" in system.content and _BEFORE in human.content
    assert hub.closed


async def test_propose_mode_logs_the_cleanup_and_saves_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, workspace: str
) -> None:
    hub = _Hub(_BEFORE)
    _wire(monkeypatch, hub, _Model(Cleaned(content=_AFTER, summary="Dropped a timeline.")))

    with caplog.at_level(logging.INFO, logger=memory_maintenance.__name__):
        assert await memory_maintenance.maintain("propose") == "proposed"

    assert hub.pushed == []
    [proposal] = [r for r in caplog.records if "proposes" in r.getMessage()]
    assert (proposal.before_chars, proposal.after_chars) == (len(_BEFORE), len(_AFTER))  # type: ignore[attr-defined]
    assert proposal.summary == "Dropped a timeline."  # type: ignore[attr-defined]
    assert proposal.removed_lines == 2  # type: ignore[attr-defined]
    # What the cleanup removes is what must not end up in logs.
    assert "means production" not in str(vars(proposal))
    assert "the deploy failed" not in str(vars(proposal))


@pytest.mark.parametrize(
    ("content", "outcome"),
    [
        (_BEFORE, "unchanged"),
        (_BEFORE + "- Robin only acts on langchain-ai repositories.\n", "rejected"),
        ("", "rejected"),
        ("  \n", "rejected"),
    ],
)
async def test_the_file_only_ever_gets_shorter(
    monkeypatch: pytest.MonkeyPatch, workspace: str, content: str, outcome: Outcome
) -> None:
    hub = _Hub(_BEFORE)
    _wire(monkeypatch, hub, _Model(Cleaned(content=content, summary="")))

    assert await memory_maintenance.maintain("edit") == outcome

    assert hub.pushed == []


async def test_a_run_saving_between_pull_and_push_wins_until_the_next_day(
    monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    hub = _Hub(_BEFORE, conflict=True)
    _wire(monkeypatch, hub, _Model(Cleaned(content=_AFTER, summary="")))

    assert await memory_maintenance.maintain("edit") == "conflict"

    assert len(hub.pushed) == 1 and hub.closed


async def test_a_model_failure_fails_the_job_without_touching_the_file(
    monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    hub = _Hub(_BEFORE)
    _wire(monkeypatch, hub, _Model(TimeoutError("The model timed out")))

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
    hub, model = _Hub(content), _Model(Cleaned(content=_AFTER, summary=""))
    _wire(monkeypatch, hub, model)

    assert await memory_maintenance.maintain(mode) == outcome

    assert model.asked == [] and hub.pushed == []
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
