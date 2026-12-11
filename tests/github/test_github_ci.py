"""Unit tests for GitHub CI read helpers used by the auto-fix flow."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest

from openswe.github import ci as github_ci
from openswe.github import http as github_http
from openswe.github.http import GitHubClient, RepoClient


def _repo() -> RepoClient:
    return GitHubClient(MagicMock(headers={})).repo("o", "r")


def _response(url: str, payload: object, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, json=payload, request=httpx2.Request("GET", url))


async def test_required_checks_merge_branch_protection_and_every_ruleset_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branch = {
        "protection": {
            "required_status_checks": {
                "contexts": ["lint"],
                "checks": [{"context": "unit tests", "app_id": 1}],
            }
        }
    }
    filler = [{"type": "pull_request", "parameters": {}}] * 99
    rules_pages = {
        "1": [
            *filler,
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": "e2e", "integration_id": -1},
                        {"context": github_ci.REVIEW_CHECK_RUN_NAME},
                        {"context": "Open SWE Review"},
                        {"context": "Robin Auto-fix"},
                        {"context": "Open SWE Auto-fix"},
                    ]
                },
            },
        ],
        "2": [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "deploy"}]},
            }
        ],
    }

    async def request(
        _client: object, _method: str, url: str, params: dict[str, str] | None = None, **_: object
    ) -> httpx2.Response:
        if "/rules/" in url:
            page = (params or {})["page"]
            response = _response(url, rules_pages[page])
            if page == "1":
                response.headers["Link"] = f'<{url}?page=2>; rel="next"'
            return response
        return _response(url, branch)

    monkeypatch.setattr(github_http, "github_request", request)

    required = await github_ci.RequiredCheck.for_branch(_repo(), "main")

    assert required == {
        github_ci.RequiredCheck("lint"),
        github_ci.RequiredCheck("unit tests", 1),
        github_ci.RequiredCheck("e2e"),
        github_ci.RequiredCheck("deploy"),
    }
    assert github_ci.unreported_required_checks(
        required,
        [{"name": "unit tests", "app": {"id": 2}}, {"name": "e2e", "app": {"id": 9}}],
        [{"context": "lint"}, {"context": "unit tests"}],
    ) == ["deploy", "unit tests"]


def _credentialed_repo(token: str = "t") -> RepoClient:
    http = MagicMock()
    http.headers = {"Authorization": f"token {token}"}
    return GitHubClient(http).repo("o", "r")


@pytest.mark.parametrize("fails_first", [False, True])
async def test_recent_required_checks_come_from_the_shared_cache(
    monkeypatch: pytest.MonkeyPatch, fails_first: bool
) -> None:
    reads: list[str] = []
    contexts = ["lint"]
    failing = fails_first

    async def request(_client: object, _method: str, url: str, **_: object) -> httpx2.Response:
        reads.append(url)
        if failing:
            return _response(url, {"message": "boom"}, 500)
        if "/rules/" in url:
            return _response(url, [{"type": "workflows"}])
        return _response(url, {"protection": {"required_status_checks": {"contexts": contexts}}})

    monkeypatch.setattr(github_http, "github_request", request)
    for_branch = github_ci.RequiredCheck.for_branch

    if fails_first:
        assert await for_branch(_credentialed_repo(), "main", recent=True) is None
        failing = False
        reads.clear()
    assert await for_branch(_credentialed_repo(), "main", recent=True) == {
        github_ci.RequiredCheck("lint")
    }
    assert len(reads) == 2
    contexts = ["deploy"]
    # The kept answer serves every flag, and a different token reads its own.
    assert (
        await for_branch(_credentialed_repo(), "main", recent=True, require_mappable_rules=True)
        is None
    )
    assert len(reads) == 2
    assert await for_branch(_credentialed_repo("u"), "main", recent=True) == {
        github_ci.RequiredCheck("deploy")
    }
    assert len(reads) == 4
    # A caller that needs it fresh reads GitHub and refreshes the kept answer.
    assert await for_branch(_credentialed_repo(), "main") == {github_ci.RequiredCheck("deploy")}
    assert await for_branch(_credentialed_repo(), "main", recent=True) == {
        github_ci.RequiredCheck("deploy")
    }
    assert len(reads) == 6


@pytest.mark.parametrize("rule_type", [None, "workflows", "code_scanning"])
async def test_required_checks_unavailable_is_none(
    monkeypatch: pytest.MonkeyPatch, rule_type: str | None
) -> None:
    async def request(_client: object, _method: str, url: str, **_: object) -> httpx2.Response:
        if rule_type is None:
            return _response(url, {"message": "boom"}, 500)
        return _response(
            url,
            [{"type": rule_type}]
            if "/rules/" in url
            else {"protection": {"required_status_checks": {"contexts": ["lint"]}}},
        )

    monkeypatch.setattr(github_http, "github_request", request)

    assert (
        await github_ci.RequiredCheck.for_branch(_repo(), "main", require_mappable_rules=True)
        is None
    )
    assert await github_ci.RequiredCheck.for_branch(_repo(), "main") == (
        None if rule_type is None else {github_ci.RequiredCheck("lint")}
    )


async def test_commit_statuses_keep_the_latest_per_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def request(_client: object, _method: str, url: str, **_: object) -> httpx2.Response:
        return _response(
            url,
            {
                "statuses": [
                    {"id": 2, "context": "ci", "state": "success"},
                    {"id": 1, "context": "ci", "state": "failure"},
                ]
            },
        )

    monkeypatch.setattr(github_http, "github_request", request)

    assert await _repo().commit_statuses("s") == [{"id": 2, "context": "ci", "state": "success"}]


async def test_write_permission_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def request(_client: object, _method: str, url: str, **_: object) -> httpx2.Response:
        return _response(url, {"message": "boom"}, 500)

    monkeypatch.setattr(github_http, "github_request", request)

    assert not await _repo().can_write("bob")
    assert not await _repo().can_write("")


def test_baby_sit_skill_names_every_robin_check() -> None:
    skill = (Path(__file__).parents[2] / "mda/skills/baby-sit/SKILL.md").read_text()

    assert [name for name in github_ci.OPEN_SWE_CHECK_NAMES if f"`{name}`" not in skill] == []


def test_commit_check_failures_are_the_failing_runs_and_statuses() -> None:
    checks = github_ci.CommitChecks(
        runs=[
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "failure"},
            {"id": 2, "name": "tests", "status": "completed", "conclusion": "success"},
            {"id": 3, "name": "e2e", "status": "in_progress", "conclusion": None},
            {"id": 6, "name": "build", "status": "completed", "conclusion": "cancelled"},
            {"id": 7, "name": "lint", "status": "completed", "conclusion": "stale"},
        ],
        statuses=[
            {"id": 4, "context": "deploy", "state": "error"},
            {"id": 5, "context": "docs", "state": "success"},
        ],
    )

    assert checks.failures == [
        github_ci.CheckFailure(name="lint", conclusion="failure", url="", run_id=1),
        github_ci.CheckFailure(name="build", conclusion="cancelled", url="", run_id=6),
        github_ci.CheckFailure(name="deploy", conclusion="error", url="", run_id=None),
    ]


def _suite(
    suite_id: int,
    runs: list[dict[str, object]],
    *,
    slug: str | None = "github-actions",
    more: bool = False,
) -> dict[str, object]:
    actions = slug == "github-actions"
    return {
        "databaseId": suite_id,
        "app": {"databaseId": 15368 if actions else 1, "slug": slug} if slug else None,
        "workflowRun": {"event": "pull_request", "workflow": {"databaseId": 7}}
        if actions
        else None,
        "checkRuns": {"pageInfo": {"hasNextPage": more}, "nodes": runs},
    }


def _graphql_run(run_id: int, status: str, conclusion: str | None) -> dict[str, object]:
    return {
        "databaseId": run_id,
        "name": "tests" if run_id < 30 else "scan",
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": f"https://ci.example/{run_id}",
        "url": f"https://github.com/o/r/runs/{run_id}",
    }


def test_commit_ci_reads_graphql_in_rest_terms_without_superseded_reruns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    suites = [
        _suite(1, [_graphql_run(10, "COMPLETED", "TIMED_OUT")]),
        _suite(2, [_graphql_run(20, "IN_PROGRESS", None)]),
        _suite(3, [_graphql_run(30, "COMPLETED", "SUCCESS")], slug="socket"),
        _suite(4, [], slug=None),
    ]
    commit = {
        "oid": "a" * 40,
        "status": {
            "contexts": [
                {"context": "deploy", "state": "FAILURE", "targetUrl": "https://d"},
                {"context": "docs", "state": "EXPECTED", "targetUrl": None},
            ]
        },
        "checkSuites": {"pageInfo": {"hasNextPage": False}, "nodes": suites},
    }

    ci = github_http.CommitCI.from_graphql(commit, "o/r")

    assert ci is not None
    assert [
        (run["id"], run["status"], run["conclusion"], run["html_url"], run["app"]["id"])
        for run in ci.runs
    ] == [
        (20, "in_progress", None, "https://ci.example/20", 15368),
        (30, "completed", "success", "https://github.com/o/r/runs/30", 1),
    ]
    assert ci.statuses == [
        {"context": "deploy", "state": "failure", "target_url": "https://d"},
        {"context": "docs", "state": "pending", "target_url": None},
    ]
    assert github_ci.CommitChecks.of(ci).state == "failure"

    assert not caplog.records

    suites[-1] = _suite(4, [], slug=None, more=True)
    assert github_http.CommitCI.from_graphql(commit, "o/r") is None
    # The CI fallback monitor counts this record; its fields name the cause.
    assert [(r.repo_full_name, r.ci_graphql_gap) for r in caplog.records] == [("o/r", "more_runs")]


def _withheld_fields(
    path: list[object], field: str = "workflowRun", indices: tuple[int, ...] = (0, 1)
) -> list[dict[str, object]]:
    """GitHub's errors for a token that reads Checks but not a suite's ``field``."""
    return [
        {
            "type": "FORBIDDEN",
            "message": "Resource not accessible by integration",
            "path": [*path, "checkSuites", "nodes", index, field],
        }
        for index in indices
    ]


def _withheld_commit(
    sha: str, field: str = "workflowRun", *, empty_suite: bool = False
) -> dict[str, object]:
    suites = [
        _suite(1, [_graphql_run(10, "COMPLETED", "FAILURE")]),
        _suite(2, [_graphql_run(20, "COMPLETED", "SUCCESS")]),
    ]
    if empty_suite:
        suites.append(_suite(3, [], slug=None))
    else:
        for suite in suites:
            suite[field] = None
    return {
        "oid": sha,
        "status": {"contexts": [{"context": "deploy", "state": "SUCCESS", "targetUrl": None}]},
        "checkSuites": {"pageInfo": {"hasNextPage": False}, "nodes": suites},
    }


@pytest.mark.parametrize(
    ("field", "empty_suite"), [("workflowRun", False), ("app", False), ("app", True)]
)
async def test_ci_reads_keep_checks_when_github_withholds_suite_fields(
    monkeypatch: pytest.MonkeyPatch, field: str, empty_suite: bool
) -> None:
    sha = "a" * 40
    commit = _withheld_commit(sha, field, empty_suite=empty_suite)
    indices = (2,) if empty_suite else (0, 1)
    answers = {
        "query CommitCI(": {
            "data": {"repository": {"object": commit}},
            "errors": _withheld_fields(["repository", "object"], field, indices),
        },
        "query PullRequestCI(": {
            "data": {
                "repository": {
                    "pullRequest": {
                        "state": "OPEN",
                        "headRefOid": sha,
                        "headRefName": "feature",
                        "baseRefName": "main",
                        "commits": {"nodes": [{"commit": commit}]},
                    }
                }
            },
            "errors": _withheld_fields(
                ["repository", "pullRequest", "commits", "nodes", 0, "commit"], field, indices
            ),
        },
    }
    answers["query PullRequestHeadChecks("] = answers["query PullRequestCI("]
    actions = {"id": 15368, "slug": "github-actions"}
    rest = {
        "/check-runs": {
            "total_count": 2,
            "check_runs": [
                {"id": 10, "name": "tests", "conclusion": "failure", "app": actions},
                {"id": 20, "name": "tests", "conclusion": "success", "app": actions},
            ],
        },
        "/status": {"total_count": 1, "statuses": [{"context": "deploy", "state": "success"}]},
        "/actions/runs": {"total_count": 0, "workflow_runs": []},
    }
    urls: list[str] = []

    async def request(
        _client: object, _method: str, url: str, json: dict[str, str] | None = None, **_: object
    ) -> httpx2.Response:
        urls.append(url)
        if json is None:
            return _response(url, next(body for end, body in rest.items() if url.endswith(end)))
        answer = next(body for name, body in answers.items() if name in json["query"])
        return _response(url, answer)

    monkeypatch.setattr(github_http, "github_request", request)
    repo = _repo()

    commit_ci = await repo.commit_ci(sha)
    pull_ci = await repo.pull_request(1).ci()
    head = await repo.pull_request(1).head_checks()

    pinned = github_ci.RequiredCheck("tests", 15368)
    for ci in (commit_ci, pull_ci.checks):
        # A suite with a workflow run is Actions', so its reruns supersede as over REST.
        expected = [(20, "success")] if field == "app" else [(10, "failure"), (20, "success")]
        assert [(run["id"], run["conclusion"]) for run in ci.runs] == expected
        assert [status["context"] for status in ci.statuses] == ["deploy"]
        assert pinned.reported_by(ci.runs, ci.statuses)
    if field == "workflowRun":
        assert head.runs is None
    else:
        assert head.runs is not None
        assert [(run["id"], run["conclusion"]) for run in head.runs] == [
            (10, "failure"),
            (20, "success"),
        ]
    assert urls == [github_http.GITHUB_GRAPHQL] * 3


async def test_required_checks_pinned_to_a_withheld_app_are_reread_over_rest() -> None:
    hidden = {"id": 30, "name": "Corridor Review", "status": "completed", "app": {"id": None}}
    shown = {**hidden, "conclusion": "success", "app": {"id": 1177339, "slug": "corridor"}}
    checks = github_ci.CommitChecks(runs=[{**hidden, "conclusion": "success"}], statuses=[])
    repo = MagicMock()
    repo.commit_ci_over_rest = AsyncMock(return_value=github_http.CommitCI([shown], []))
    pinned = {github_ci.RequiredCheck("Corridor Review", 1177339)}

    assert checks.unreported(pinned) == ["Corridor Review"]
    assert (await checks.with_required_apps(repo, "a" * 40, pinned)).unreported(pinned) == []
    # A check any app may report counts the run as GraphQL read it.
    anyone = {github_ci.RequiredCheck("Corridor Review", None)}
    assert await checks.with_required_apps(repo, "a" * 40, anyone) is checks
    repo.commit_ci_over_rest.assert_awaited_once_with("a" * 40, fresh=False)


async def test_commit_ci_raises_graphql_errors_outside_workflow_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = "a" * 40
    errors = [
        *_withheld_fields(["repository", "object"]),
        {"type": "FORBIDDEN", "message": "denied", "path": ["repository", "object", "status"]},
    ]

    async def request(_client: object, _method: str, url: str, **_: object) -> httpx2.Response:
        return _response(
            url, {"data": {"repository": {"object": _withheld_commit(sha)}}, "errors": errors}
        )

    monkeypatch.setattr(github_http, "github_request", request)

    with pytest.raises(github_http.GraphQLError) as raised:
        await _repo().commit_ci(sha)
    assert raised.value.errors == errors


@pytest.mark.parametrize("graphql_denial", ["FORBIDDEN", 403])
@pytest.mark.parametrize("rest_status", [200, 403])
async def test_pull_ci_reads_over_rest_when_graphql_is_denied(
    monkeypatch: pytest.MonkeyPatch, graphql_denial: str | int, rest_status: int
) -> None:
    sha = "a" * 40
    rest = {
        "/pulls/1": {
            "state": "open",
            "merged": False,
            "head": {"sha": sha, "ref": "feature"},
            "base": {"ref": "main"},
        },
        "/check-runs": {
            "total_count": 1,
            "check_runs": [
                {"id": 10, "name": "tests", "status": "completed", "conclusion": "failure"}
            ],
        },
        "/status": {"total_count": 0, "statuses": []},
    }

    async def request(_client: object, _method: str, url: str, **_: object) -> httpx2.Response:
        if url == github_http.GITHUB_GRAPHQL:
            if isinstance(graphql_denial, int):
                return _response(url, {"message": "Resource not accessible"}, graphql_denial)
            denied = {"type": graphql_denial, "message": "denied", "path": ["repository"]}
            return _response(url, {"data": {"repository": None}, "errors": [denied]})
        if rest_status != 200:
            return _response(url, {"message": "Resource not accessible"}, rest_status)
        return _response(url, next(body for end, body in rest.items() if url.endswith(end)))

    monkeypatch.setattr(github_http, "github_request", request)

    result = await github_http.read_result(_repo().pull_request(1).ci())

    if rest_status != 200:
        assert (result.value, result.status) == (None, "forbidden")
        return
    ci = result.value
    assert ci is not None
    assert (ci.state, ci.head_sha, ci.head_ref, ci.base_ref) == ("open", sha, "feature", "main")
    assert github_ci.CommitChecks.of(ci.checks).state == "failure"
