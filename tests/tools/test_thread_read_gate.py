"""`get_thread` and `list_threads` accept a login's recent pass of the GitHub login gate;
everything that writes asks GitHub every time."""

import asyncio
import importlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from langgraph_api import cache
from langgraph_api.utils.cache import LRUCache

from openswe import run_config
from openswe.github.org_membership import MembershipVerificationError, Org
from openswe.threads import handlers
from openswe.threads.index import IndexedThread
from tests.tools.test_threads import _AUTOMATION_ID, _automation_run

threads_tool = importlib.import_module("openswe.tools.threads")

_THREAD_ID = "thread-1"


@dataclass
class _GitHub:
    """The org's members as GitHub answers for them, and every membership check made."""

    members: set[str] = field(default_factory=lambda: {"octocat"})
    unavailable: bool = False
    checks: list[str] = field(default_factory=list)
    now: float = 0.0

    async def verify_active_member(self, username: str) -> bool:
        self.checks.append(username)
        if self.unavailable:
            raise MembershipVerificationError(status_codes=(502,))
        return username in self.members

    def run_as(self, monkeypatch: pytest.MonkeyPatch, login: str) -> None:
        config = {"configurable": {"github_login": login}}
        monkeypatch.setattr(threads_tool, "get_config", lambda: config)
        monkeypatch.setattr(run_config, "get_config", lambda: config)

    @staticmethod
    async def reads() -> list[bool]:
        """Whether `list_threads` and then `get_thread` got past the gate.

        Past it, `get_thread` still refuses the thread, someone else's private one.
        """
        listed = await threads_tool.list_threads()
        fetched = await threads_tool.get_thread(_THREAD_ID)
        refused = {"success": False, "error": threads_tool._NO_READER}
        assert listed == refused or listed["success"] is True
        assert fetched == refused or fetched["status_code"] == 404
        return [listed != refused, fetched != refused]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    github = _GitHub()
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "acme")

    async def verify_active_member(org: Org, username: str) -> bool:
        assert org.name == "acme"
        return await github.verify_active_member(username)

    monkeypatch.setattr(Org, "verify_active_member", verify_active_member)
    monkeypatch.setattr(LRUCache, "_get_time", lambda self: github.now)
    monkeypatch.setattr(
        threads_tool,
        "list_dashboard_threads_page",
        AsyncMock(return_value={"items": [], "limit": 25, "offset": 0, "hasMore": False}),
    )
    now = datetime.now(UTC)
    monkeypatch.setattr(handlers, "langgraph_client", lambda: None)
    monkeypatch.setattr(
        threads_tool.THREADS,
        "get",
        AsyncMock(
            return_value=IndexedThread(
                thread_id=_THREAD_ID,
                runtime="mda",
                metadata={"visibility": "private", "owner_login": "someone-else"},
                status="idle",
                created_at=now,
                updated_at=now,
            )
        ),
    )
    github.run_as(monkeypatch, "octocat")
    return github


async def test_reads_within_a_minute_of_a_pass_do_not_ask_github_again(
    github: _GitHub, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=threads_tool.__name__)

    assert await github.reads() == [True, True]
    github.now = 59
    assert await github.reads() == [True, True]

    assert github.checks == ["octocat"]
    asked = [r.gate_cached for r in caplog.records if r.message == "Thread read gate asked"]
    assert asked == [False, True, True, True]


async def test_a_kept_pass_still_checks_the_thread_itself(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    checked = Mock(wraps=handlers.assert_thread_readable)
    monkeypatch.setattr(handlers, "assert_thread_readable", checked)
    await threads_tool.list_threads()

    fetched = await threads_tool.get_thread(_THREAD_ID)

    assert github.checks == ["octocat"]
    assert fetched["status_code"] == 404
    checked.assert_called_once_with(
        {"visibility": "private", "owner_login": "someone-else"}, "octocat", None
    )


@pytest.mark.parametrize("admin", ["octocat", "octocat@acme.test"])
async def test_an_admin_is_checked_with_github_on_every_read(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub, admin: str
) -> None:
    # An admin's reads reach other people's private threads.
    monkeypatch.setenv("CONFIGURED_ADMINS", admin)
    config = {"configurable": {"github_login": "octocat", "user_email": "octocat@acme.test"}}
    monkeypatch.setattr(threads_tool, "get_config", lambda: config)
    monkeypatch.setattr(run_config, "get_config", lambda: config)
    assert await threads_tool.list_threads() != {"success": False, "error": threads_tool._NO_READER}
    readable = Mock(wraps=handlers.assert_thread_readable)
    monkeypatch.setattr(handlers, "assert_thread_readable", readable)
    fetched = await threads_tool.get_thread(_THREAD_ID)
    # Past the gate and the thread's own check, which refuses a member who is no admin.
    assert fetched.get("status_code") != 404
    readable.assert_called_once()
    assert github.checks == ["octocat", "octocat"]

    github.members.clear()

    refused = {"success": False, "error": threads_tool._NO_READER}
    assert await threads_tool.list_threads() == refused
    assert await threads_tool.get_thread(_THREAD_ID) == refused


async def test_a_pass_is_checked_again_after_a_minute(github: _GitHub) -> None:
    assert await github.reads() == [True, True]
    github.members.clear()
    github.now = 59
    assert await github.reads() == [True, True]

    github.now = 61
    assert await github.reads() == [False, False]
    assert github.checks == ["octocat", "octocat", "octocat"]


async def test_an_access_change_on_github_drops_every_pass_at_once(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    clock = {"ms": 1_000_000}
    monkeypatch.setattr(threads_tool._ReadGate, "_now_ms", staticmethod(lambda: clock["ms"]))
    assert await github.reads() == [True, True]
    github.members.clear()
    clock["ms"] += 20_000

    await threads_tool.forget_thread_read_passes()

    assert await github.reads() == [False, False]
    assert github.checks == ["octocat", "octocat", "octocat"]


async def test_a_check_github_answered_before_an_access_change_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    clock = {"ms": 1_000_000}
    monkeypatch.setattr(threads_tool._ReadGate, "_now_ms", staticmethod(lambda: clock["ms"]))
    verify = github.verify_active_member

    async def removed_while_asked(username: str) -> bool:
        member = await verify(username)
        # GitHub answers, then the removal's webhook lands before the pass is written.
        clock["ms"] += 1_000
        await threads_tool.forget_thread_read_passes()
        return member

    monkeypatch.setattr(github, "verify_active_member", removed_while_asked)
    assert await threads_tool.list_threads() != {"success": False, "error": threads_tool._NO_READER}
    monkeypatch.setattr(github, "verify_active_member", verify)
    github.members.clear()

    assert await github.reads() == [False, False]


async def test_a_pass_after_an_access_change_is_kept_again(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    clock = {"ms": 1_000_000}
    monkeypatch.setattr(threads_tool._ReadGate, "_now_ms", staticmethod(lambda: clock["ms"]))
    await threads_tool.forget_thread_read_passes()
    clock["ms"] += threads_tool._ReadGate.CLOCK_SKEW_MS + 1

    assert await github.reads() == [True, True]
    assert await github.reads() == [True, True]

    assert github.checks == ["octocat"]


async def test_a_read_within_the_minute_does_not_extend_the_pass(github: _GitHub) -> None:
    await github.reads()
    github.now = 59
    await github.reads()
    github.now = 61
    await github.reads()

    assert github.checks == ["octocat", "octocat"]


async def test_a_refusal_is_not_kept(github: _GitHub) -> None:
    github.members.clear()
    assert await github.reads() == [False, False]
    assert github.checks == ["octocat", "octocat"]

    github.members.add("octocat")
    assert await github.reads() == [True, True]
    assert github.checks == ["octocat", "octocat", "octocat"]


async def test_a_failed_check_is_not_kept(github: _GitHub) -> None:
    github.unavailable = True
    assert await github.reads() == [False, False]
    assert github.checks == ["octocat", "octocat"]

    github.unavailable = False
    assert await github.reads() == [True, True]
    assert github.checks == ["octocat", "octocat", "octocat"]


async def test_an_outage_after_a_pass_expires_refuses(github: _GitHub) -> None:
    await github.reads()
    github.unavailable = True
    github.now = 61

    assert await github.reads() == [False, False]


async def _raises(*args: object) -> None:
    raise ConnectionError("cache unavailable")


async def _hangs(*args: object) -> None:
    await asyncio.sleep(60)


@pytest.mark.parametrize("failure", [_raises, _hangs])
@pytest.mark.parametrize("operation", ["_cache_get", "_cache_set"])
async def test_a_cache_that_cannot_answer_means_github_is_asked(
    monkeypatch: pytest.MonkeyPatch,
    github: _GitHub,
    operation: str,
    failure: Callable[..., Awaitable[None]],
) -> None:
    monkeypatch.setattr(threads_tool._ReadGate, "CACHE_TIMEOUT", 0.01)
    monkeypatch.setattr(cache, operation, failure)

    assert await github.reads() == [True, True]
    assert github.checks == ["octocat", "octocat"]

    github.members.clear()
    assert await github.reads() == [False, False]


async def test_forgetting_passes_times_out_when_the_cache_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threads_tool._ReadGate, "FORGET_TIMEOUT", 0.01)
    monkeypatch.setattr(cache, "_cache_set", _hangs)

    with pytest.raises(TimeoutError):
        await threads_tool.forget_thread_read_passes()


async def test_only_a_pass_is_kept_and_nothing_about_the_member(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    kept = AsyncMock()
    monkeypatch.setattr(cache, "_cache_set", kept)
    monkeypatch.setattr(threads_tool._ReadGate, "_now_ms", staticmethod(lambda: 1_000_000))

    await threads_tool.list_threads()

    ((key, value, ttl),) = (call.args for call in kept.await_args_list)
    assert "octocat" not in key
    # When GitHub was asked.
    assert value == b"1000000"
    assert ttl.total_seconds() == 60


async def test_write_tools_ask_github_right_after_a_kept_pass(github: _GitHub) -> None:
    assert await github.reads() == [True, True]
    github.members.clear()

    refused = [
        await threads_tool.resolve_thread_actor(),
        await threads_tool.manage_thread("thread-1", "cancel"),
        await threads_tool.start_thread(title="Fix", instructions="Fix the race"),
        await threads_tool.reorder_thread_pins(["thread-1"]),
        await threads_tool.reorder_sidebar_threads(["thread-1"]),
    ]

    assert refused == [
        None,
        {"success": False, "error": threads_tool._NO_WRITER},
        {"success": False, "error": threads_tool._NO_WRITER},
        {"ok": False, "error": threads_tool._NO_WRITER},
        {"ok": False, "error": threads_tool._NO_WRITER},
    ]
    assert github.checks == ["octocat"] * 6
    # The trade-off: the removed member's reads still pass until the minute is up.
    assert await github.reads() == [True, True]
    assert github.checks == ["octocat"] * 6


async def test_a_write_tools_pass_is_not_kept_for_reads(github: _GitHub) -> None:
    assert await threads_tool.resolve_thread_actor() is not None

    assert await github.reads() == [True, True]
    assert github.checks == ["octocat", "octocat"]


async def test_logins_do_not_share_a_pass_and_case_does_not_split_one(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    assert await github.reads() == [True, True]

    github.run_as(monkeypatch, "OctoCat")
    assert await github.reads() == [True, True]
    assert github.checks == ["octocat"]

    github.run_as(monkeypatch, "hubot")
    assert await github.reads() == [False, False]
    assert github.checks == ["octocat", "hubot", "hubot"]


async def test_a_changed_allowlist_asks_github_again(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    assert await github.reads() == [True, True]

    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "acme,")
    assert await github.reads() == [True, True]
    assert github.checks == ["octocat"]

    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "someone-else")
    assert await github.reads() == [True, True]
    assert github.checks == ["octocat", "octocat"]


async def test_the_pass_is_looked_up_for_the_login_finally_used(github: _GitHub) -> None:
    assert await github.reads() == [True, True]
    followup = {
        "messages": [
            {
                "type": "human",
                "content": (
                    '<input-message sender="github:reviewer" surface="web" kind="human">\n'
                    "Show me the thread\n</input-message>"
                ),
            }
        ]
    }

    listed = await threads_tool.list_threads(state=followup)

    assert listed == {"success": False, "error": threads_tool._NO_READER}
    assert github.checks == ["octocat", "reviewer"]


async def test_an_automation_still_reads_without_the_gate(
    monkeypatch: pytest.MonkeyPatch, github: _GitHub
) -> None:
    kept = AsyncMock()
    monkeypatch.setattr(cache, "_cache_set", kept)
    page = _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
    )

    listed = await threads_tool.list_threads(scope="automation", automation_id=_AUTOMATION_ID)

    assert listed["success"] is True
    page.assert_awaited_once()
    assert github.checks == []
    kept.assert_not_awaited()
