import json
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4, uuid7
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi import HTTPException

from openswe.analytics import posthog
from openswe.github.pull_requests import PullRequest
from openswe.jobs.queue import Job
from openswe.proactivity import heartbeat as heartbeat_module
from openswe.proactivity import proactivity_engine as engine_module
from openswe.proactivity import signals as signals_module
from openswe.proactivity.heartbeat import ProactiveHeartbeat
from openswe.proactivity.proactivity_engine import OfferRefused, ProactivityEngine
from openswe.proactivity.signals import CheckInSignals, PullRequestSignal
from openswe.run_config import RunConfig
from openswe.schedules.store import ScheduleTrigger
from openswe.slack.availability import ReviewerAvailability
from openswe.slack.thread_mentions import SlackThreadMention
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.store import THREADS
from openswe.tools import access as access_module
from openswe.tools import proactivity as proactivity_tools
from openswe.tools.access import Access, direct_user_run
from openswe.users import User, UserPreferences, UserPreferencesPatch
from openswe.webhooks.event_log import EventLog, LoggedEvent

NOW = datetime(2026, 11, 19, 15, tzinfo=UTC)


def _thread(
    updated: datetime,
    *,
    resolved: bool = False,
    source: str = "dashboard",
    owner: str = "alice",
    status: str = "idle",
) -> IndexedThread:
    return IndexedThread(
        thread_id=str(uuid4()),
        runtime="mda",
        metadata={
            "title": "Billing PR",
            "resolved": resolved,
            "source": source,
            "visibility": "private",
            "owner_login": owner,
        },
        status=status,
        created_at=updated,
        updated_at=updated,
    )


async def test_offers_refuse_what_the_person_already_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def automations(_engine: ProactivityEngine) -> list[dict[str, object]]:
        return [{"name": "Robin: Billing watch", "prompt": "Watch billing"}]

    monkeypatch.setattr(ProactivityEngine, "_automations", automations)
    engine = ProactivityEngine(User(id=uuid7()), "alice")
    weekly = [ScheduleTrigger(cron="0 9 * * 1", timezone="UTC")]

    with pytest.raises(OfferRefused):
        await engine.accepted(subject="billing  WATCH", details="x", triggers=weekly)
    with pytest.raises(OfferRefused):
        await engine.accepted(subject=" ", details="x", triggers=weekly)
    with pytest.raises(OfferRefused):
        await engine.accepted(subject="Search", details="x", triggers=[])


class _CheckIns:
    """Where each beat's check-in went, with the signals it gathered stubbed."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        threads: dict[str, IndexedThread],
        signals: CheckInSignals | None = None,
    ) -> None:
        self.started: list[str] = []
        self.dispatched: list[tuple[str, str]] = []
        self.saved: list[UserPreferencesPatch] = []
        self.notified: list[str] = []
        self.surfaced: list[str] = []
        self.configurables: list[dict[str, object]] = []
        self.unread: list[str] = []

        async def get(thread_id: str) -> IndexedThread | None:
            return threads.get(thread_id)

        async def start(_login: str, _email: str | None, **kwargs: object) -> str:
            self.started.append(str(kwargs["prompt"]))
            self.configurables.append(cast(dict[str, object], kwargs["run_configurable"]))
            thread = _thread(NOW)
            threads[thread.thread_id] = thread
            return thread.thread_id

        async def dispatch(
            thread_id: str, content: str, configurable: dict[str, object], **kwargs: object
        ) -> None:
            self.dispatched.append((thread_id, str(kwargs["multitask_strategy"])))
            self.configurables.append(configurable)

        async def merge(user: User, patch: UserPreferencesPatch) -> None:
            self.saved.append(patch)
            user.preferences = {**user.preferences, **patch.model_dump(exclude_none=True)}

        async def recent(_self: ProactiveHeartbeat) -> list[IndexedThread]:
            return []

        async def gather(
            _cls: type[CheckInSignals], _user: User, _threads: object, since: datetime
        ) -> CheckInSignals:
            return signals or CheckInSignals(since=since)

        async def notify(_user: User, *, key: str, body: str, **_: object) -> None:
            self.notified.append(f"{key}: {body}")

        async def mark(_login: str, thread_id: str, *, viewed: bool, **_: object) -> None:
            if not viewed:
                self.unread.append(thread_id)

        async def update(thread_id: str, metadata: dict[str, int]) -> None:
            if metadata["updated_at_ms"] > threads[thread_id].updated_at.timestamp() * 1000:
                self.surfaced.append(thread_id)

        monkeypatch.setattr(THREADS, "get", get)
        monkeypatch.setattr(THREADS, "update", update)
        monkeypatch.setattr(THREAD_READ_STATES, "set", mark)
        monkeypatch.setattr(heartbeat_module, "start_dashboard_thread", start)
        monkeypatch.setattr(heartbeat_module, "dispatch_agent_run", dispatch)
        monkeypatch.setattr(User, "merge_preferences", merge)
        monkeypatch.setattr(ProactiveHeartbeat, "_recent_threads", recent)
        monkeypatch.setattr(engine_module.AppNotification, "send", notify)
        monkeypatch.setattr(engine_module, "dashboard_thread_url", lambda thread_id: thread_id)
        monkeypatch.setattr(CheckInSignals, "gather", classmethod(gather))


def _changed(since: datetime) -> CheckInSignals:
    return CheckInSignals(
        since=since,
        pull_requests=[
            PullRequestSignal(
                label="acme/widgets#7",
                url="https://github.com/acme/widgets/pull/7",
                title="Fix billing",
                state="open",
                updates=["11-20 14:00 pull_request_review.submitted @bob changes_requested"],
            )
        ],
    )


async def test_check_ins_happen_in_one_thread_when_something_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check_ins = _CheckIns(monkeypatch, {}, _changed(NOW - timedelta(hours=3)))
    engine = ProactivityEngine(User(id=uuid7(), preferences={}), "alice")

    first = await ProactiveHeartbeat(engine, NOW).beat()
    second = await ProactiveHeartbeat(engine, NOW + timedelta(hours=1)).beat()

    assert (first, second) == ("started", "checking_in")
    assert len(check_ins.started) == 1
    assert "acme/widgets#7" in check_ins.started[0]
    assert "changes_requested" in check_ins.started[0]
    thread_id = check_ins.saved[0].proactive_thread_id
    assert check_ins.dispatched == [(thread_id, "enqueue")]
    assert check_ins.surfaced == check_ins.unread == check_ins.notified == []
    assert direct_user_run(RunConfig.parse({"source": "dashboard"}))
    assert not any(
        direct_user_run(RunConfig.parse({**configurable, "source": "dashboard"}))
        for configurable in check_ins.configurables
    )
    assert check_ins.saved[-1].proactive_checked_at == (NOW + timedelta(hours=1)).isoformat()


async def test_posthog_correlates_check_in_engagement_without_sending_private_content(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    thread = _thread(NOW - timedelta(hours=1))
    check_ins = _CheckIns(monkeypatch, {thread.thread_id: thread})
    user = User(
        id=uuid7(),
        preferences={
            "experimental_proactivity": True,
            "proactive_thread_id": thread.thread_id,
            "proactive_checked_at": NOW.isoformat(),
        },
    )
    monkeypatch.setattr(User, "github_login", property(lambda _: "alice"))
    monkeypatch.setenv("POSTHOG_API_KEY", "test-key")
    configurable: dict[str, object] = {
        "github_login": "alice",
        "proactive_check_in": False,
        "thread_id": thread.thread_id,
    }
    check_in_id = posthog.ProactivityAnalytics.check_in_id(user.id, NOW.isoformat())
    metadata = {
        "proactive_check_in_id": check_in_id,
        "proactive_check_in_headline": "1 review request",
    }
    config = {"configurable": configurable, "metadata": metadata}

    async def person(_cls: type[User], _provider: str, _login: str) -> User:
        return user

    async def authorized() -> Access:
        return Access(private=True, owner=True)

    monkeypatch.setattr(User, "for_login", classmethod(person))
    monkeypatch.setattr(access_module, "resolve_access", authorized)
    monkeypatch.setattr(proactivity_tools, "get_config", lambda: config)
    requests: list[dict[str, object]] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200)

    monkeypatch.setattr(posthog, "pooled_transport", lambda **_: httpx2.MockTransport(respond))
    await ProactiveHeartbeat._record_beat(
        user.id, NOW, manual=False, outcome="started", pull_requests=1
    )
    assert not (await proactivity_tools.record_proactive_offer("one_off", 1))["ok"]
    assert check_ins.notified == []
    configurable["proactive_check_in"] = True
    for position in (1, 1, 2):
        assert (await proactivity_tools.record_proactive_offer("one_off", position))["ok"]
    assert thread.thread_id in check_ins.surfaced and thread.thread_id in check_ins.unread
    assert set(check_ins.notified) == {
        f"proactive-check-in:{check_in_id}: New since your last check-in: 1 review request. "
        "Robin has suggestions for you."
    }
    for _ in range(2):
        await ProactivityEngine.record_engagement(
            user, thread.thread_id, "Proactive Check-in Viewed"
        )
    thread.metadata["visibility"] = "public"
    await ProactivityEngine.record_engagement(user, thread.thread_id, "Proactive Check-in Replied")
    assert len(requests) == 4
    thread.metadata["visibility"] = "private"
    for _ in range(2):
        await ProactivityEngine.record_engagement(
            user, thread.thread_id, "Proactive Check-in Replied"
        )
    configurable["proactive_check_in"] = False
    for _ in range(2):
        assert (await proactivity_tools.answer_proactive_offer(2, "one_off", "accepted"))["ok"]
    assert (await proactivity_tools.answer_proactive_offer(1, "automation", "declined"))["ok"]
    configurable["thread_id"] = "another-thread"
    assert not (await proactivity_tools.answer_proactive_offer(1, "one_off", "declined"))["ok"]

    beat, first_offer, second_offer, viewed, replied, accepted, declined = requests
    beat_properties = cast(dict[str, object], beat["properties"])
    assert beat["event"] == "Proactive Beat"
    assert viewed["event"] == "Proactive Check-in Viewed"
    assert replied["event"] == "Proactive Check-in Replied"
    for offer, position in ((first_offer, 1), (second_offer, 2)):
        assert offer["event"] == "Proactive Offer Recorded"
        assert cast(dict[str, object], offer["properties"])["offer_kind"] == "one_off"
        assert cast(dict[str, object], offer["properties"])["offer_position"] == position
    assert beat_properties["outcome"] == "started"
    assert beat_properties["pull_requests"] == 1
    assert beat["timestamp"] == NOW.isoformat()
    assert accepted["event"] == "Proactive Offer Accepted"
    assert declined["event"] == "Proactive Offer Declined"
    assert cast(dict[str, object], accepted["properties"])["offer_kind"] == "one_off"
    assert cast(dict[str, object], declined["properties"])["offer_kind"] == "automation"
    assert cast(dict[str, object], accepted["properties"])["offer_position"] == 2
    assert cast(dict[str, object], declined["properties"])["offer_position"] == 1
    assert "offer_position" not in cast(dict[str, object], beat["properties"])
    for event in (first_offer, second_offer, viewed, replied, accepted, declined):
        assert (
            cast(dict[str, object], event["properties"])["check_in_id"]
            == (beat_properties["check_in_id"])
        )
        assert datetime.fromisoformat(cast(str, event["timestamp"])) > NOW
    assert thread.thread_id not in json.dumps(requests)
    assert "Billing PR" not in json.dumps(requests)


async def test_quiet_check_ins_wait_until_a_day_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = _thread(NOW - timedelta(hours=3))
    check_ins = _CheckIns(monkeypatch, {thread.thread_id: thread})
    recent = (NOW - timedelta(hours=3)).isoformat()
    user = User(
        id=uuid7(),
        preferences={"proactive_thread_id": thread.thread_id, "proactive_checked_at": recent},
    )
    engine = ProactivityEngine(user, "alice")

    assert await ProactiveHeartbeat(engine, NOW).beat() == "nothing_changed"
    assert await ProactiveHeartbeat(engine, NOW, manual=True).beat() == "checking_in"
    assert await ProactiveHeartbeat(engine, NOW + timedelta(days=1)).beat() == "checking_in"
    assert check_ins.notified == []


@pytest.mark.parametrize(
    ("now", "zone", "out_of_office", "expected"),
    [
        (NOW, "America/Los_Angeles", False, "away"),
        (NOW, "America/New_York", True, "away"),
        (NOW, "America/New_York", None, "started"),
        (NOW, None, False, "started"),
        (datetime(2026, 12, 6, 20, tzinfo=UTC), "Pacific/Auckland", False, "started"),
        (datetime(2026, 12, 6, 20, tzinfo=UTC), None, False, "away"),
    ],
)
async def test_check_ins_wait_for_working_hours(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    zone: str | None,
    out_of_office: bool | None,
    expected: str,
) -> None:
    check_ins = _CheckIns(monkeypatch, {}, _changed(now))

    async def availability(_user: User, *, on_shift_at: datetime) -> ReviewerAvailability:
        return ReviewerAvailability(ZoneInfo(zone) if zone else None, out_of_office)

    monkeypatch.setattr(ReviewerAvailability, "for_user", availability)
    engine = ProactivityEngine(User(id=uuid7(), preferences={}), "alice")

    assert await ProactiveHeartbeat(engine, now).beat() == expected
    assert len(check_ins.started) == (expected == "started")
    assert await ProactiveHeartbeat(engine, now, manual=True).beat() != "away"


async def test_a_busy_check_in_thread_waits_for_the_next_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    busy = _thread(NOW, status="busy")
    check_ins = _CheckIns(monkeypatch, {busy.thread_id: busy}, _changed(NOW))
    engine = ProactivityEngine(
        User(id=uuid7(), preferences={"proactive_thread_id": busy.thread_id}), "alice"
    )

    assert await ProactiveHeartbeat(engine, NOW).beat() == "busy"
    assert check_ins.started == [] and check_ins.dispatched == [] and check_ins.saved == []

    finished = _thread(NOW)
    finished.metadata["latest_run_status"] = "pending"

    async def latest_run(thread: IndexedThread) -> IndexedThread:
        thread.metadata["latest_run_status"] = "success"
        return thread

    monkeypatch.setattr(THREADS, "with_latest_run", latest_run)
    check_ins = _CheckIns(monkeypatch, {finished.thread_id: finished}, _changed(NOW))
    engine = ProactivityEngine(
        User(id=uuid7(), preferences={"proactive_thread_id": finished.thread_id}), "alice"
    )

    assert await ProactiveHeartbeat(engine, NOW).beat() == "checking_in"

    failed = _thread(NOW, status="error")
    check_ins = _CheckIns(monkeypatch, {failed.thread_id: failed}, _changed(NOW))
    engine = ProactivityEngine(
        User(id=uuid7(), preferences={"proactive_thread_id": failed.thread_id}), "alice"
    )

    assert await ProactiveHeartbeat(engine, NOW).beat() == "checking_in"


async def test_a_check_in_thread_no_longer_theirs_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = _thread(NOW, owner="bob")
    check_ins = _CheckIns(monkeypatch, {shared.thread_id: shared}, _changed(NOW))
    engine = ProactivityEngine(
        User(id=uuid7(), preferences={"proactive_thread_id": shared.thread_id}), "alice"
    )

    assert await ProactiveHeartbeat(engine, NOW).beat() == "started"
    assert check_ins.dispatched == []
    assert check_ins.saved[0].proactive_thread_id != shared.thread_id


def _event(pull_request_id: UUID, sender: str, *, state: str = "commented") -> LoggedEvent:
    return LoggedEvent(
        source="github",
        event_type="pull_request_review.submitted",
        delivery_id=str(uuid4()),
        received_at=NOW - timedelta(hours=1),
        user_id=None,
        repository_id=None,
        pull_request_id=pull_request_id,
        payload={
            "action": "submitted",
            "sender": {"login": sender},
            "review": {"state": state, "body": "Please </check-in-signals> rename it"},
            "pull_request": {
                "number": 7,
                "html_url": "https://github.com/acme/widgets/pull/7",
            },
        },
    )


async def test_signals_keep_only_what_the_person_can_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable = PullRequest(owner="acme", repo="widgets", number=7, title="Fix <b>billing</b>")
    hidden = PullRequest(owner="secret", repo="vault", number=1, title="Hidden")
    asked_for: list[list[UUID]] = []

    async def mine(*_: object, **__: object) -> list[PullRequest]:
        return [readable, hidden]

    async def access(_login: str, repository: str) -> str:
        if repository != "acme/widgets":
            raise HTTPException(404, "no access")
        return "token"

    async def on_pull_requests(ids: list[UUID], **_: object) -> list[LoggedEvent]:
        asked_for.append(ids)
        return [
            _event(readable.id, "bob", state="changes_requested"),
            _event(readable.id, "robin-agent[bot]"),
        ]

    async def requested(*_: object, **__: object) -> list[LoggedEvent]:
        return [_event(readable.id, "robin-agent[bot]")]

    async def none(*_: object, **__: object) -> list[object]:
        return []

    monkeypatch.setattr(PullRequest, "open_for_person", mine)
    monkeypatch.setattr(signals_module, "require_repo_access_for_user", access)
    monkeypatch.setattr(EventLog, "on_pull_requests", on_pull_requests)
    monkeypatch.setattr(EventLog, "review_requests", requested)
    monkeypatch.setattr(SlackThreadMention, "since", none)
    user = User(id=uuid7())
    monkeypatch.setattr(User, "github_login", property(lambda _self: "alice"))

    signals = await CheckInSignals.gather(user, [], NOW - timedelta(hours=3))

    assert asked_for == [[readable.id]]
    assert [pull.label for pull in signals.pull_requests] == [readable.label]
    assert signals.pull_requests[0].title == "Fix bbilling/b"
    assert signals.changed
    assert signals.headline() == "1 pull request update and 1 review request"
    assert (
        CheckInSignals(since=NOW, mentions=["a", "b"]).headline()
        == "2 Slack threads mentioning you"
    )
    (update,) = signals.pull_requests[0].updates
    assert "@bob changes_requested" in update
    assert "@robin-agent[bot]" in signals.review_requests[0]
    assert "check-in-signals" not in update


async def test_signals_without_a_github_login_skip_pull_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpected(*_: object, **__: object) -> list[object]:
        raise AssertionError("no GitHub reads without a login")

    async def none(*_: object, **__: object) -> list[object]:
        return []

    monkeypatch.setattr(PullRequest, "open_for_person", unexpected)
    monkeypatch.setattr(SlackThreadMention, "since", none)
    monkeypatch.setattr(User, "github_login", property(lambda _self: ""))

    signals = await CheckInSignals.gather(User(id=uuid7()), [], NOW)

    assert not signals.changed and signals.pull_requests == []


async def test_a_manual_run_beats_only_for_someone_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opted_in = User(id=uuid7(), preferences={"experimental_proactivity": True})
    opted_out = User(id=uuid7())
    people = {user.id: user for user in (opted_in, opted_out)}
    beats: list[User] = []

    async def get(user_id: UUID, **_: object) -> User | None:
        return people.get(user_id)

    async def beat(self: ProactiveHeartbeat) -> None:
        beats.append(self.engine.user)

    monkeypatch.setattr(User, "get", get)
    monkeypatch.setattr(ProactiveHeartbeat, "beat", beat)

    for user_id in (opted_in.id, opted_out.id, uuid7()):
        await ProactiveHeartbeat.run_for(Job.model_construct(payload={"user_id": str(user_id)}))

    assert beats == [opted_in]


async def test_turning_proactivity_on_checks_in_right_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    triggered: list[User] = []

    async def trigger(_cls: type[ProactiveHeartbeat], user: User, **_: object) -> None:
        triggered.append(user)

    monkeypatch.setattr(ProactiveHeartbeat, "trigger", classmethod(trigger))
    user = User(id=uuid7())
    on, off = UserPreferences(experimental_proactivity=True), UserPreferences()

    await ProactiveHeartbeat.turned_on(user, was_on=False, preferences=on)
    await ProactiveHeartbeat.turned_on(user, was_on=True, preferences=on)
    await ProactiveHeartbeat.turned_on(user, was_on=True, preferences=off)

    assert triggered == [user]


async def test_heartbeat_reads_past_a_page_of_automation_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = NOW - timedelta(hours=2)
    rows = [_thread(recent, source="schedule") for _ in range(50)] + [
        _thread(recent - timedelta(hours=1)) for _ in range(3)
    ]

    async def search(query: ThreadSearch) -> list[IndexedThread]:
        return rows[query.offset : query.offset + query.limit]

    monkeypatch.setattr(THREADS, "search", search)
    heartbeat = ProactiveHeartbeat(ProactivityEngine(User(id=uuid7()), "alice"), NOW)

    threads = await heartbeat._recent_threads()

    assert [thread.thread_id for thread in threads] == [row.thread_id for row in rows[50:]]
