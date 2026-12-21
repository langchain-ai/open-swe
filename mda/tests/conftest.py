import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest
from managed_deepagents import _sandbox_binding
from rt import backend


class UserConfigIsolation:
    """Points what tools write per user at a throwaway directory for one pytest process.

    A test that ran ``git config --global`` with only ``HOME`` changed once wrote Robin's
    bot identity into the developer's ``$XDG_CONFIG_HOME/git/config``. ``XDG_CONFIG_HOME``
    also holds ``gh``'s login and hosts. Tracing is off so a developer's LangSmith key
    never posts test runs; a test that wants tracing turns it on itself.

    A copy of the backend's ``tests/support/user_config.py``, which this project cannot import.
    """

    # The developer's values, as the first pytest process saw them; nested runs inherit
    # an already isolated environment.
    _DEVELOPER = "ROBIN_TESTS_DEVELOPER_CONFIG"

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="robin-tests-"))
        self.git_config = self.root / ".gitconfig"
        self.env: dict[str, str | None] = {
            "HOME": str(self.root),
            "GIT_CONFIG_GLOBAL": str(self.git_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "XDG_CONFIG_HOME": str(self.root / "config"),
            # The SDK reads the ``*_TRACING_V2`` names first, so a test's LANGSMITH_TRACING wins.
            "LANGSMITH_TRACING": "false",
            "LANGSMITH_TRACING_V2": None,
            "LANGCHAIN_TRACING_V2": None,
        }
        self.saved = {name: os.environ.get(name) for name in [*self.env, self._DEVELOPER]}
        self.developer: dict[str, str | None] = json.loads(
            self.saved[self._DEVELOPER] or "null"
        ) or {
            **{name: self.saved[name] for name in self.env},
            "HOME": str(Path.home()),
        }

    def apply(self) -> None:
        (self.root / "config").mkdir()
        self._set({**self.env, self._DEVELOPER: json.dumps(self.developer)})

    def restore(self) -> None:
        self._set(self.saved)
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def _set(env: dict[str, str | None]) -> None:
        for name, value in env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def developer_git_configs(self) -> list[Path]:
        """Where ``git config --global`` writes for the developer, outside of tests."""
        if global_config := self.developer["GIT_CONFIG_GLOBAL"]:
            return [Path(global_config)]
        xdg = self.developer["XDG_CONFIG_HOME"]
        home = Path(self.developer["HOME"] or Path.home())
        return [home / ".gitconfig", Path(xdg or home / ".config") / "git" / "config"]


_USER_CONFIG = pytest.StashKey[UserConfigIsolation]()


def pytest_configure(config: pytest.Config) -> None:
    """Before collection, so every subprocess a test or import starts inherits it."""
    isolation = UserConfigIsolation()
    isolation.apply()
    config.stash[_USER_CONFIG] = isolation


def pytest_unconfigure(config: pytest.Config) -> None:
    if isolation := config.stash.get(_USER_CONFIG, None):
        isolation.restore()


@pytest.fixture
def user_config(request: pytest.FixtureRequest) -> UserConfigIsolation:
    return request.config.stash[_USER_CONFIG]


@pytest.fixture(autouse=True)
def listed_specs(monkeypatch: pytest.MonkeyPatch) -> backend.ListedSpecs:
    """The tool specs the process has read, none at each test's start: catalogs that name
    the same specs share them, as two tests' catalogs often do."""
    kept = backend.ListedSpecs(2)
    monkeypatch.setattr(backend, "LISTED_SPECS", kept)
    return kept


@pytest.fixture(autouse=True)
def sandbox_bindings(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, str | None]]:
    """Each thread's sandbox binding (``ls_mda_sandbox_binding``), as ``{thread: {name: id}}``,
    kept here instead of in the Agent Server's thread metadata, which tests have none of."""
    bindings: dict[str, dict[str, str | None]] = {}

    def read(thread_id: str, *, deployed: bool) -> dict[str, str | None] | None:
        return dict(bindings.get(thread_id, {})) if deployed else None

    def record(thread_id: str, name: str, sandbox_id: str | None, _bound: object) -> None:
        bindings.setdefault(thread_id, {})[name] = sandbox_id

    monkeypatch.setattr(_sandbox_binding, "read_bound_sandboxes", read)
    monkeypatch.setattr(_sandbox_binding, "record_bound_sandbox", record)
    return bindings
