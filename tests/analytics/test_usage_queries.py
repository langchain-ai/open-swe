"""PostgreSQL reporting preserves usage cohorts, identities, and disclosure rules."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from openswe.analytics import directory, queries
from openswe.analytics.health import UsageHealthPayload
from openswe.database import analytics as database
from openswe.database import postgres
from tests.analytics.conftest import initialize_database

NOW = datetime(2026, 9, 11, tzinfo=UTC)


@pytest.fixture
async def usage_db(deployment_db, monkeypatch):
    await initialize_database()
    async with postgres.transaction() as conn:
        await conn.execute(
            text("UPDATE deployment_metadata SET reporting_cutover_at = :cutover"),
            {"cutover": NOW - timedelta(days=90)},
        )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(queries, "datetime", FixedDatetime)
    return database.workspace_id()


async def insert(table, *, workspace_id=None, **values):
    values = {"workspace_id": workspace_id or database.workspace_id(), **values}
    async with postgres.transaction() as conn:
        await conn.execute(
            text(
                f"INSERT INTO {table} ({', '.join(values)}) "
                f"VALUES ({', '.join(':' + key for key in values)})"
            ),
            values,
        )


async def person(login=None, email=None, **kwargs):
    person_id = uuid4()
    await insert(
        "identity_directory",
        person_id=person_id,
        github_login=login,
        email=email,
        anonymize_after=NOW + timedelta(days=365),
        **kwargs,
    )
    return person_id


async def run(person_id, *, age=1, duration=None, model_id=None, tokens=None, **kwargs):
    run_id = uuid4()
    started = NOW - timedelta(days=age)
    await insert(
        "run_projection",
        run_id=run_id,
        user_id=person_id,
        started_at=started,
        terminal_at=started + timedelta(seconds=duration) if duration is not None else None,
        configured_model_id=model_id,
        total_tokens=tokens,
        **kwargs,
    )
    return run_id


async def pr(person_id, *, age=1, state="open", additions=0, deletions=0, **kwargs):
    pr_id = uuid4()
    await insert(
        "pr_projection",
        pr_id=pr_id,
        repository_id=uuid4(),
        opened_at=NOW - timedelta(days=age),
        current_state=state,
        model_attribution_quality="unavailable",
        **kwargs,
    )
    await insert(
        "pr_usage_projection",
        pr_id=pr_id,
        user_id=person_id,
        additions=additions,
        deletions=deletions,
        changed_files=1,
        observed_at=NOW,
        event_id=uuid4(),
        **{k: v for k, v in kwargs.items() if k == "workspace_id"},
    )
    return pr_id


async def feedback(
    person_id: UUID | None,
    *,
    age: int = 1,
    withdrawn_at: datetime | None = None,
    workspace_id: UUID | None = None,
) -> UUID:
    feedback_id = uuid4()
    await insert(
        "feedback_projection",
        workspace_id=workspace_id,
        feedback_id=feedback_id,
        user_id=person_id,
        sentiment="positive",
        submitted_at=NOW - timedelta(days=age),
        withdrawn_at=withdrawn_at,
    )
    return feedback_id


async def report(**kwargs):
    return await queries.usage_leaderboard(
        **{"period": "7d", "limit": 100, "current_login": None, "current_email": None, **kwargs}
    )


async def test_usage_ranks_run_and_pr_cohorts_with_cost_coverage(usage_db):
    alice = await person("alice", "alice@example.com", display_name="Alice Example")
    bob = await person("bob", "bob@example.com")
    carol = await person("carol", "carol@example.com")
    stale = await person("stale")
    model = uuid4()
    await insert("model_directory", model_id=model, provider_model_id="model-a")
    first_thread = uuid4()
    second_thread = uuid4()
    first_run = await run(
        alice,
        duration=60,
        model_id=model,
        configured_effort="high",
        tokens=4,
        thread_id=first_thread,
    )
    await run(
        alice,
        duration=120,
        model_id=model,
        configured_effort="high",
        tokens=7,
        thread_id=first_thread,
    )
    await run(alice, duration=-1, tokens=3, thread_id=second_thread)
    await run(alice, tokens=6, thread_id=second_thread)
    await run(alice, age=8, duration=10000, tokens=9999)
    await run(alice, age=-1, duration=10000, tokens=9999)
    await run(stale, age=8)
    await run(carol)
    await insert(
        "latest_cost_projection",
        run_id=first_run,
        observation_revision=2,
        observed_at=NOW,
        status="partial",
        cost_usd=1.25,
        total_tokens=100,
        source="langsmith",
        event_id=uuid4(),
    )
    await pr(alice, additions=12, deletions=8)
    await pr(alice, age=8, state="merged", additions=500)
    await pr(bob, state="merged", additions=1, deletions=2)
    await pr(stale, age=8)
    foreign = uuid4()
    outsider = await person("outside", workspace_id=foreign)
    await run(outsider, workspace_id=foreign)
    await pr(outsider, state="merged", additions=10000, workspace_id=foreign)

    result = await report(limit=2, current_login=" ALICE ")
    assert result["total_members"] == 3
    assert result["current_user_rank"] == 2
    assert [r["rank"] for r in result["rows"]] == [1, 2]
    row = result["rows"][1]
    assert row["user"] == {
        "name": "Alice Example",
        "github_login": "alice",
        "email": "alice@example.com",
        "avatar_url": "https://github.com/alice.png?size=80",
    }
    assert row["invocations"] == row["agent_runs"] == 4
    assert row["threads"] == 2
    assert row["avg_invocation_seconds"] == row["avg_run_seconds"] == 90
    assert row["avg_thread_seconds"] == 180
    assert row["favorite_model"] == "model-a"
    assert row["favorite_model_effort"] == "high"
    assert row["prs_opened"] == 1
    assert row["merged_prs"] == 0
    assert row["merged_prs_per_thread"] == 0
    assert row["agent_loc"] == 20
    assert row["additions"] == 12
    assert row["deletions"] == 8
    assert row["total_tokens"] == 116
    assert row["total_cost_usd"] == 1.25
    assert row["invocations_without_cost"] == 3
    assert row["invocations_with_partial_cost"] == 1
    assert result["invocations_without_cost"] == 4
    assert result["rows"][0]["user"]["email"] is None
    assert result["rows"][0]["user"]["github_login"] is None
    assert (await report(limit=0))["rows"][0]["rank"] == 1
    assert [row["rank"] for row in (await report(limit=1, offset=1))["rows"]] == [2]


async def test_usage_separates_bot_activity_before_ranking_and_pagination(usage_db):
    alice = await person("alice")
    bot = await person("robin-agent[bot]")
    await run(alice, tokens=10, thread_id=uuid4())
    bot_run = await run(bot, tokens=100, thread_id=uuid4())
    await pr(bot, state="merged", additions=500)
    await feedback(bot)
    await insert(
        "latest_cost_projection",
        run_id=bot_run,
        observation_revision=1,
        observed_at=NOW,
        status="partial",
        cost_usd=2.5,
        source="langsmith",
        event_id=uuid4(),
    )

    result = await report(limit=1, current_login="alice", sort="total_tokens", direction="desc")
    assert result["total_members"] == 1
    assert result["current_user_rank"] == 1
    assert result["next_cursor"] is None
    assert result["rows"][0]["user"]["github_login"] == "alice"
    assert result["rows"][0]["rank"] == 1
    assert not result["rows"][0]["is_top_feedback_contributor"]
    assert result["bot_activity"] == {
        "accounts": 1,
        "invocations": 1,
        "threads": 1,
        "total_tokens": 100,
        "total_cost_usd": 2.5,
        "invocations_without_cost": 0,
        "invocations_with_partial_cost": 1,
    }
    assert result["invocations_without_cost"] == 1
    assert result["invocations_with_partial_cost"] == 1

    async with postgres.transaction() as conn:
        await conn.execute(
            text("DELETE FROM run_projection WHERE user_id = :user"), {"user": alice}
        )
    bots_only = await report()
    assert bots_only["rows"] == []
    assert bots_only["total_members"] == 0
    assert bots_only["bot_activity"] == result["bot_activity"]


async def test_usage_sorting_happens_before_pagination(usage_db):
    alice = await person("alice", display_name="Alice")
    bob = await person("bob", display_name="bob")
    carol = await person("carol", display_name="Carol")
    await run(alice, tokens=10)
    await run(bob, tokens=30)
    await run(carol, tokens=20)

    first = await report(limit=2, sort="total_tokens", direction="desc")
    assert [row["user"]["name"] for row in first["rows"]] == ["bob", "Carol"]
    second = await report(
        limit=2,
        cursor=first["next_cursor"],
        sort="total_tokens",
        direction="desc",
    )
    assert [row["user"]["name"] for row in second["rows"]] == ["Alice"]
    with pytest.raises(ValueError, match="invalid usage leaderboard cursor"):
        await report(
            limit=2,
            cursor=first["next_cursor"],
            sort="user",
            direction="asc",
        )


async def test_aliases_and_pr_only_members_preserve_privacy(usage_db):
    canonical = await person("named", "named@example.com")
    email_only = await person(email="private@example.com")
    alias = uuid4()
    await insert("identity_aliases", alias_person_id=alias, person_id=canonical)
    await run(alias)
    await run(canonical)
    await pr(alias, state="merged")
    await pr(email_only, additions=2)
    ordinary = await report()
    assert ordinary["total_members"] == 2
    assert ordinary["rows"][0]["invocations"] == 2
    assert ordinary["rows"][0]["prs_opened"] == 1
    assert ordinary["rows"][1]["user"] == {
        "name": "Robin user",
        "github_login": None,
        "email": None,
        "avatar_url": None,
    }
    own = await report(limit=2, current_email=" PRIVATE@EXAMPLE.COM ")
    assert own["current_user_rank"] == 2
    assert own["rows"][1]["user"]["name"] == "private"
    assert own["rows"][1]["user"]["email"] == "private@example.com"
    admin = await report(admin=True)
    assert admin["rows"][0]["user"]["github_login"] == "named"
    assert admin["rows"][1]["user"]["name"] == "private"
    assert all(row["user"]["email"] is None for row in admin["rows"])


@pytest.mark.parametrize("direction", ["asc", "desc"])
async def test_feedback_sort_preserves_snapshot_and_ties_across_pages(
    usage_db: UUID, monkeypatch: pytest.MonkeyPatch, direction: queries.SortDirection
) -> None:
    first = await person("first", display_name="Same")
    second = await person("second", display_name="Same")
    zero = await person("zero")
    await feedback(first, age=7)
    withdrawn = await feedback(second, age=7)
    await run(zero)
    expected = await report(sort="feedback_given", direction=direction)
    first_page = await report(limit=1, sort="feedback_given", direction=direction)

    class LaterDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(days=2)

    monkeypatch.setattr(queries, "datetime", LaterDatetime)
    await feedback(first, age=-1)
    await feedback(await person("new"), age=-1)
    async with postgres.transaction() as conn:
        await conn.execute(
            text(
                "UPDATE feedback_projection SET withdrawn_at = :withdrawn WHERE feedback_id = :id"
            ),
            {"withdrawn": NOW + timedelta(days=1), "id": withdrawn},
        )
    actual = first_page["rows"]
    cursor = first_page["next_cursor"]
    while cursor:
        page = await report(limit=1, cursor=cursor, sort="feedback_given", direction=direction)
        assert page["as_of"] == first_page["as_of"]
        assert page["total_members"] == 3
        actual.extend(page["rows"])
        cursor = page["next_cursor"]
    assert actual == expected["rows"]
    assert [row["is_top_feedback_contributor"] for row in actual] == (
        [False, True, True] if direction == "asc" else [True, True, False]
    )
    assert [row["feedback_given"] for row in actual] == (
        [0, 1, 1] if direction == "asc" else [1, 1, 0]
    )
    with pytest.raises(queries.InvalidUsageCursor):
        await report(cursor=first_page["next_cursor"], sort="rank", direction=direction)


async def test_reviewer_uses_publication_recording_and_surfacing_cohorts(usage_db):
    reviewed_pr = uuid4()
    for pr_id, count, age in [
        (reviewed_pr, 2, 1),
        (reviewed_pr, 0, 2),
        (uuid4(), 0, 1),
        (uuid4(), 9, 8),
    ]:
        await insert(
            "review_projection",
            review_id=uuid4(),
            pr_id=pr_id,
            published_at=NOW - timedelta(days=age),
            finding_count=count,
        )
    initial = uuid4()
    changed = uuid4()
    findings = [
        # Recent surfaced finding resolved on a later revision.
        (1, 1, "resolved", "high", "security", initial, changed, 2),
        # Older recording remains in the recent surfaced cohort.
        (8, 1, "resolved", "medium", "correctness", initial, initial, 3),
        (1, 1, "dismissed", "low", "style", initial, None, 1),
        (1, 1, "open", "high", "security", initial, None, 4),
        # Unpublished findings contribute severity/category only.
        (1, None, "open", "critical", "security", initial, None, 20),
        # Older surfaced and future records belong to neither recent cohort.
        (8, 8, "resolved", "critical", "old", initial, changed, 50),
        (-1, -1, "resolved", "critical", "future", initial, changed, 50),
    ]
    for recorded_age, surfaced_age, state, severity, category, first, resolved, replies in findings:
        await insert(
            "finding_usage_projection",
            finding_id=uuid4(),
            pr_id=uuid4(),
            repository_id=uuid4(),
            recorded_at=NOW - timedelta(days=recorded_age),
            surfaced_at=NOW - timedelta(days=surfaced_age) if surfaced_age is not None else None,
            current_state=state,
            severity=severity,
            category=category,
            first_seen_revision_id=first,
            resolved_revision_id=resolved,
            human_replies=replies,
            observed_at=NOW,
            event_id=uuid4(),
        )
    await insert(
        "review_projection",
        workspace_id=uuid4(),
        review_id=uuid4(),
        pr_id=uuid4(),
        published_at=NOW,
        finding_count=20,
    )
    stats = (await report())["reviewer_stats"]
    assert stats["reviewed_prs"] == 2
    assert stats["prs_with_findings"] == 1
    assert stats["findings_recorded"] == 4
    assert stats["surfaced_findings"] == 4
    assert stats["addressed_findings"] == 2
    assert stats["resolved_after_update"] == 1
    assert stats["dismissed_findings"] == 1
    assert stats["unresolved_surfaced_findings"] == 1
    assert stats["resolution_rate"] == 0.5
    assert stats["human_replies"] == 10
    assert stats["severity_counts"] == {"high": 2, "low": 1, "critical": 1}
    assert stats["top_categories"] == [
        {"name": "security", "count": 3},
        {"name": "style", "count": 1},
    ]


async def test_reports_require_activation_and_exclude_pre_cutover_facts(usage_db):
    user = await person("member")
    await run(user, age=2)
    await run(user, age=0)
    await pr(user, age=2, state="merged")
    await pr(user, age=0, additions=3)
    for age in (0, 2):
        await insert(
            "review_projection",
            review_id=uuid4(),
            pr_id=uuid4(),
            published_at=NOW - timedelta(days=age),
            finding_count=1,
        )
        await insert(
            "finding_usage_projection",
            finding_id=uuid4(),
            pr_id=uuid4(),
            repository_id=uuid4(),
            recorded_at=NOW - timedelta(days=age),
            surfaced_at=NOW - timedelta(days=age),
            current_state="open",
            severity="high",
            category="security",
            human_replies=1,
            observed_at=NOW,
            event_id=uuid4(),
        )
    async with postgres.transaction() as conn:
        await conn.execute(
            text("UPDATE deployment_metadata SET reporting_cutover_at = :cutover"),
            {"cutover": NOW - timedelta(days=1)},
        )
    result = await report(period="all")
    assert result["rows"][0]["invocations"] == 1
    assert result["rows"][0]["prs_opened"] == 1
    assert result["rows"][0]["merged_prs"] == 0
    assert result["reviewer_stats"]["reviewed_prs"] == 1
    assert result["reviewer_stats"]["findings_recorded"] == 1
    assert result["reviewer_stats"]["surfaced_findings"] == 1
    assert result["reviewer_stats"]["human_replies"] == 1
    assert result["reporting_cutover_at"] == (NOW - timedelta(days=1)).isoformat()
    outcomes = await queries.pr_merge_rate_by_model(period="all", admin=True)
    assert outcomes["cohorts"] == []
    async with postgres.transaction() as conn:
        await conn.execute(text("UPDATE deployment_metadata SET reporting_cutover_at = NULL"))
    with pytest.raises(RuntimeError, match="not been activated"):
        await report()
    with pytest.raises(RuntimeError, match="not been activated"):
        await queries.pr_merge_rate_by_model(period="all")


@pytest.mark.parametrize("reuse", ["login", "email", "both"])
async def test_reused_handles_do_not_transfer_an_immutable_owners_usage(usage_db, reuse):
    provisional = await directory.resolve_person(github_login="original", email="old@example.com")
    await run(provisional)
    original = await directory.resolve_person(
        immutable_person_key=123, github_login="original", email="old@example.com"
    )
    await run(original)
    login = "original" if reuse in {"login", "both"} else "new-owner"
    email = "old@example.com" if reuse in {"email", "both"} else "new@example.com"
    new_owner = await directory.resolve_person(
        immutable_person_key=456, github_login=login, email=email
    )
    assert new_owner != original
    assert await directory.resolve_person(github_login=login, email=email) == new_owner
    if reuse in {"login", "both"}:
        assert await directory.resolve_person(github_login=login) == new_owner
    if reuse in {"email", "both"}:
        assert await directory.resolve_person(email=email) == new_owner
    await run(new_owner)
    result = await report(current_login=login, current_email=email)
    assert result["total_members"] == 2
    assert sorted(row["invocations"] for row in result["rows"]) == [1, 2]
    own = next(row for row in result["rows"] if row["rank"] == result["current_user_rank"])
    assert own["invocations"] == 1
    async with postgres.connection() as conn:
        assert (
            await conn.scalar(
                text("SELECT person_id FROM identity_aliases WHERE alias_person_id = :alias"),
                {"alias": provisional},
            )
            == original
        )
    assert await directory.resolve_person(immutable_person_key=123) == original


async def test_review_only_members_are_included_and_sortable(usage_db):
    await person("reviewer")
    other = await person("other")
    await run(other)
    user_id = uuid4()
    async with postgres.transaction() as conn:
        await conn.execute(text("INSERT INTO users (id) VALUES (:id)"), {"id": user_id})
        await conn.execute(
            text(
                "INSERT INTO user_identity (provider, external_id, user_id, login) "
                "VALUES ('github', '123', :id, 'reviewer')"
            ),
            {"id": user_id},
        )
        await conn.execute(
            text(
                "INSERT INTO completed_review (id, user_id, repository_key, pr_number, reviewed_at) "
                "VALUES (:id, :user_id, 'org/repo', 1, :now), "
                "(:old_id, :user_id, 'org/repo', 2, :old)"
            ),
            {
                "id": uuid4(),
                "old_id": uuid4(),
                "user_id": user_id,
                "now": NOW,
                "old": NOW - timedelta(days=8),
            },
        )
    result = await report(sort="prs_reviewed", direction="desc", current_login="reviewer")
    assert result["total_members"] == 2
    assert result["rows"][0]["user"]["github_login"] == "reviewer"
    assert result["rows"][0]["prs_reviewed"] == 1
    assert result["rows"][1]["prs_reviewed"] == 0


class TestUsageHealth:
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)

    async def record_run(
        self,
        *,
        started_at: datetime,
        input_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        workspace_id: UUID | None = None,
    ) -> None:
        await insert(
            "run_projection",
            workspace_id=workspace_id,
            run_id=uuid4(),
            started_at=started_at,
            input_tokens=input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=200,
        )

    async def test_cache_uses_paired_inclusive_inputs_and_workspace_bounds(self, usage_db):
        for _ in range(3):
            await self.record_run(
                started_at=datetime(2026, 11, 9, 23, 59, tzinfo=UTC),
                input_tokens=1000,
                cache_read_tokens=600,
            )
        await self.record_run(
            started_at=self.now,
            input_tokens=1000,
            cache_read_tokens=0,
        )
        for prompt, cached in [
            (10000, None),
            (None, 10000),
            (None, None),
            (-1, 0),
            (1000, -1),
            (1000, 1001),
        ]:
            await self.record_run(
                started_at=self.now,
                input_tokens=prompt,
                cache_read_tokens=cached,
            )
        for started, workspace in [
            (self.now + timedelta(seconds=1), usage_db),
            (self.now - timedelta(days=8), usage_db),
            (self.now, uuid4()),
        ]:
            await self.record_run(
                started_at=started,
                workspace_id=workspace,
                input_tokens=1000000,
                cache_read_tokens=1000000,
            )
        result = await UsageHealthPayload.read("7d", as_of=self.now)
        assert result.cache.prompt_tokens == 4000
        assert result.cache.cache_read_tokens == 1800
        assert result.cache.hit_rate == 0.45
        assert result.cache.observed_runs == 4
        assert result.cache.missing_usage_runs == 6
        assert result.cache.period_predates_fix

    async def test_cache_unknown_and_old_observations_never_become_zero_rates(self, usage_db):
        empty = await UsageHealthPayload.read("24h", as_of=self.now)
        assert empty.cache.hit_rate is None
        assert empty.cache.prompt_tokens is None
        assert empty.cache.cache_read_tokens is None
        assert empty.cache.missing_usage_runs == 0
        await self.record_run(started_at=self.now - timedelta(hours=1), input_tokens=1000)
        missing = await UsageHealthPayload.read("24h", as_of=self.now)
        assert missing.cache.hit_rate is None
        assert missing.cache.prompt_tokens is None
        assert missing.cache.missing_usage_runs == 1
        assert not missing.cache.period_predates_fix
        await self.record_run(
            started_at=datetime(2026, 11, 9, 23, 59, tzinfo=UTC),
            input_tokens=1000,
        )
        old = await UsageHealthPayload.read("7d", as_of=self.now)
        assert old.cache.hit_rate is None
        assert old.cache.prompt_tokens is None
        assert old.cache.cache_read_tokens is None
        assert old.cache.observed_runs == 0
        assert old.cache.missing_usage_runs == 2
        assert old.cache.period_predates_fix
        assert old.cache.preservation_added_at == datetime(2026, 11, 10, 3, 9, 59, tzinfo=UTC)
        await self.record_run(started_at=self.now, input_tokens=0, cache_read_tokens=0)
        zero = await UsageHealthPayload.read("24h", as_of=self.now)
        assert zero.cache.hit_rate is None
        assert zero.cache.prompt_tokens == 0
        assert zero.cache.cache_read_tokens == 0
        assert zero.cache.observed_runs == 1
        assert zero.cache.missing_usage_runs == 1

    async def test_activity_counts_people_per_day_and_spreads_all_cost_over_them(self, usage_db):
        ada = await person("ada")
        ada_on_slack = uuid4()
        await insert("identity_aliases", alias_person_id=ada_on_slack, person_id=ada)
        reviewed = await person("grace")
        bot = await person("dependabot[bot]")
        monday = datetime(2026, 11, 9, 15, tzinfo=UTC)
        tuesday = monday + timedelta(days=1)

        async def costed(user_id, started_at, entry_point, cost):
            run_id = uuid4()
            await insert(
                "run_projection",
                run_id=run_id,
                user_id=user_id,
                started_at=started_at,
                entry_point=entry_point,
            )
            if cost is not None:
                await insert(
                    "latest_cost_projection",
                    run_id=run_id,
                    observation_revision=1,
                    observed_at=started_at,
                    status="complete",
                    cost_usd=cost,
                    source="langsmith",
                    event_id=uuid4(),
                )

        await costed(ada, monday, "dashboard", 4.0)
        await costed(ada_on_slack, monday, "slack", 2.0)
        await costed(reviewed, monday, "github", 3.0)
        await costed(bot, monday, "github", 1.0)
        await costed(None, monday, "scheduled", 2.0)
        await costed(ada, tuesday, "github", 6.0)
        await costed(reviewed, tuesday, "dashboard", None)

        async with postgres.transaction() as conn:
            await conn.execute(
                text("UPDATE deployment_metadata SET collection_started_at = :started_at"),
                {"started_at": monday - timedelta(days=1)},
            )
        activity = (await UsageHealthPayload.read("7d", as_of=self.now)).activity
        # Windows end at now (Saturday noon), so Monday's 15:00 runs land in the one ending
        # Tuesday noon.
        assert [(d.ends_at, d.active_people) for d in activity.days] == [
            (self.now - timedelta(days=4), 2),
            (self.now - timedelta(days=3), 2),
        ]
        assert [d.cost_usd for d in activity.days] == [12.0, 6.0]
        assert activity.active_people == 2
        assert activity.cost_usd == 18.0
        assert activity.runs_without_cost == 1
        assert activity.cost_per_active_person_day == 4.5
        assert activity.avg_daily_active_people == pytest.approx(4 / 6)
        await costed(bot, tuesday + timedelta(days=1), "github", 1.0)
        with_bot_only_day = (await UsageHealthPayload.read("7d", as_of=self.now)).activity
        assert with_bot_only_day.avg_daily_active_people == activity.avg_daily_active_people

        empty = (await UsageHealthPayload.read("24h", as_of=self.now)).activity
        assert empty.days == []
        assert empty.cost_per_active_person_day is None
        assert empty.avg_daily_active_people == 0
        # One person either side of UTC midnight and at the window's far edge: one window,
        # one person-day, in the chart and the summary alike.
        await costed(ada, self.now - timedelta(hours=1), "dashboard", 1.0)
        await costed(ada, self.now - timedelta(hours=13), "dashboard", 1.0)
        await costed(ada_on_slack, self.now - timedelta(days=1), "slack", 1.0)
        rolling = (await UsageHealthPayload.read("24h", as_of=self.now)).activity
        assert [(d.ends_at, d.active_people) for d in rolling.days] == [(self.now, 1)]
        assert rolling.avg_daily_active_people == rolling.active_people == 1
        assert rolling.cost_per_active_person_day == rolling.days[0].cost_usd == 3.0
        week = (await UsageHealthPayload.read("7d", as_of=self.now)).activity
        assert week.avg_daily_active_people == pytest.approx(5 / 6)
        before_collection = (
            await UsageHealthPayload.read("24h", as_of=monday - timedelta(days=2))
        ).activity
        assert before_collection.avg_daily_active_people is None

    async def test_cache_respects_reporting_cutover(self, usage_db):
        cutover = self.now - timedelta(hours=2)
        await self.record_run(
            started_at=cutover - timedelta(seconds=1),
            input_tokens=1000,
            cache_read_tokens=1000,
        )
        await self.record_run(
            started_at=cutover,
            input_tokens=1000,
            cache_read_tokens=0,
        )
        async with postgres.transaction() as conn:
            await conn.execute(
                text("UPDATE deployment_metadata SET reporting_cutover_at = :cutover"),
                {"cutover": cutover},
            )
        result = await UsageHealthPayload.read("all", as_of=self.now)
        assert result.cache.hit_rate == 0
        assert result.cache.prompt_tokens == 1000
        assert result.cache.missing_usage_runs == 0
        assert result.reporting_cutover_at == cutover
        async with postgres.transaction() as conn:
            await conn.execute(text("UPDATE deployment_metadata SET reporting_cutover_at = NULL"))
        with pytest.raises(RuntimeError, match="not been activated"):
            await UsageHealthPayload.read("all", as_of=self.now)


async def test_own_usage_filters_before_totals_rank_and_pagination(usage_db):
    own = await person("own", "own@example.com")
    other = await person("other", "other@example.com")
    bot = await person("robin-agent[bot]")
    own_run = await run(own, tokens=12)
    await run(other, tokens=9000)
    await run(bot, tokens=100)
    await pr(other, state="merged", additions=1000)
    await insert(
        "latest_cost_projection",
        run_id=own_run,
        observation_revision=1,
        observed_at=NOW,
        status="complete",
        cost_usd=2.5,
        total_tokens=12,
        source="langsmith",
        event_id=uuid4(),
    )
    result = await report(own_user_id=own, current_login="own", limit=1)
    assert result["total_members"] == 1
    assert len(result["rows"]) == 1
    assert result["rows"][0]["rank"] == 1
    assert result["rows"][0]["total_tokens"] == 12
    assert result["rows"][0]["total_cost_usd"] == 2.5
    assert result["bot_activity"]["accounts"] == 0
    assert result["invocations_without_cost"] == 0
    assert result["invocations_with_partial_cost"] == 0
    assert result["next_cursor"] is None
    assert "reviewer_stats" not in result
    assert "other" not in str(result)
    empty = await report(own_user_id=uuid4())
    assert empty["rows"] == []
    assert empty["total_members"] == 0
    assert empty["bot_activity"]["accounts"] == 0
    assert empty["invocations_without_cost"] == 0
    all_users = await report(admin=True)
    assert all_users["total_members"] == 2
    assert all_users["bot_activity"]["accounts"] == 1
    assert all_users["invocations_without_cost"] == 2


async def test_own_usage_resolves_identity_alias_without_cross_person_leak(usage_db):
    canonical = await person("canonical")
    alias = uuid4()
    other = await person("other")
    await insert("identity_aliases", alias_person_id=alias, person_id=canonical)
    await run(alias, tokens=5)
    await run(other, tokens=100)
    result = await report(own_user_id=alias, current_login="canonical")
    assert result["total_members"] == 1
    assert result["rows"][0]["total_tokens"] == 5


def test_month_to_date_starts_at_midnight_utc() -> None:
    from openswe.analytics.queries import period_start

    as_of = datetime(2026, 11, 18, 12, 30, tzinfo=UTC)
    assert period_start("mtd", as_of=as_of) == datetime(2026, 11, 1, tzinfo=UTC)
