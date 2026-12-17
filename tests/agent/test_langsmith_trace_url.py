from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langsmith.utils import LangSmithError

from openswe.threads import store
from openswe.threads.store import THREADS
from openswe.trace_metadata import TRACE_PROJECT_KEY
from openswe.utils import langsmith as ls_utils
from openswe.utils.tracing import default_trace_project

_REAL_DISCOVER_TENANT_ID = ls_utils._discover_tenant_id


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    ls_utils._PROJECT_ID_CACHE.clear()
    ls_utils._TENANT_ID_CACHE.clear()
    ls_utils._PROJECT_AGENT_CACHE.clear()
    monkeypatch.setattr(ls_utils, "_discover_tenant_id", lambda: None)


def _resolver(ids: dict[str, str], *, default: str | None = None):
    async def _resolve(name: str) -> str | None:
        return ids.get(name, default)

    return _resolve


async def test_resolve_project_id_retries_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _FakeClient:
        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def read_project(self, *, project_name: str) -> None:
            calls.append(project_name)
            raise RuntimeError("403 Forbidden")

    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: _FakeClient())

    assert await ls_utils.resolve_project_id_by_name("my-deployment") is None
    assert await ls_utils.resolve_project_id_by_name("my-deployment") is None
    assert calls == ["my-deployment", "my-deployment"]


@pytest.mark.parametrize("score", [1.0, None])
async def test_create_thread_feedback_posts_thread_scope(
    monkeypatch: pytest.MonkeyPatch,
    score: float | None,
) -> None:
    requests: list[tuple[str, str, dict[str, object]]] = []
    monkeypatch.setenv("LANGSMITH_PROJECT", "my-deployment")

    class _FakeClient:
        async def _arequest_with_retries(
            self, method: str, endpoint: str, **kwargs: object
        ) -> None:
            requests.append((method, endpoint, kwargs))

    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: _FakeClient())
    monkeypatch.setattr(
        ls_utils,
        "resolve_project_id_by_name",
        _resolver({"my-deployment": "project-id"}),
    )

    result = await ls_utils.create_langsmith_thread_feedback(
        "thread-1",
        "github_pr_merged:https://github.com/lc/repo/pull/7",
        score=score,
        comment="merged",
        source_info={"source": "github_pr_merged"},
    )

    assert result is True
    assert requests == [
        (
            "POST",
            "/feedback",
            {
                "json": {
                    "id": str(
                        ls_utils._feedback_id(
                            "thread-1",
                            "github_pr_merged:https://github.com/lc/repo/pull/7",
                        )
                    ),
                    "key": "github_pr_merged:https://github.com/lc/repo/pull/7",
                    "score": score,
                    "comment": "merged",
                    "session_id": "project-id",
                    "feedback_thread_id": "thread-1",
                    "feedback_source": {
                        "type": "api",
                        "metadata": {"source": "github_pr_merged"},
                    },
                }
            },
        )
    ]


async def test_cached_ids_belong_to_the_credentials_that_produced_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rotating the key or pointing at another workspace must not reuse the old ids."""
    monkeypatch.delenv("LANGSMITH_TENANT_ID", raising=False)
    monkeypatch.setenv("LANGSMITH_API_KEY", "key-a")
    projects = {"key-a": ("pid-a", "tenant-a"), "key-b": ("pid-b", "tenant-b")}

    class _Client:
        async def read_project(self, *, project_name: str) -> object:
            project_id, tenant_id = projects[ls_utils.ENV.LANGSMITH_API_KEY.get()]
            return type("P", (), {"id": project_id, "tenant_id": tenant_id})()

    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: _Client())

    assert await ls_utils.resolve_project_id_by_name("proj") == "pid-a"
    assert await ls_utils.resolve_tenant_id() == "tenant-a"

    monkeypatch.setenv("LANGSMITH_API_KEY", "key-b")
    assert await ls_utils.resolve_project_id_by_name("proj") == "pid-b"
    assert await ls_utils.resolve_tenant_id() == "tenant-b"


async def test_tenant_id_falls_back_to_listing_projects(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def _discover() -> str:
        nonlocal calls
        calls += 1
        return "tenant-listed"

    monkeypatch.setattr(ls_utils, "_discover_tenant_id", _discover)

    assert await ls_utils.resolve_tenant_id() == "tenant-listed"
    assert await ls_utils.resolve_tenant_id() == "tenant-listed"
    assert calls == 1


# Nested: the run's trace sits inside a dashboard send's, one level down.
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("recovered-tool", "failed-model"),
        ("ambiguous", "root"),
        ("no-message", "root"),
        ("missing", None),
        ("lookup-error", None),
    ],
)
async def test_error_url_follows_terminal_failure(
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
    nested: bool,
    scenario: str,
    expected: str | None,
) -> None:
    prefix = "send." if nested else ""
    thread_url = "https://smith.example/o/tenant/projects/p/pid/t/thread"
    monkeypatch.setattr(ls_utils, "get_langsmith_trace_url", AsyncMock(return_value=thread_url))
    monkeypatch.setattr(ls_utils, "resolve_project_id_by_name", _resolver({}, default="pid"))
    start = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(ls_utils, "_project_lookup_start", AsyncMock(return_value=start))
    queries: list[dict[str, object]] = []

    def query(**kwargs: object) -> AsyncIterator[SimpleNamespace]:
        queries.append(kwargs)

        async def results() -> AsyncIterator[SimpleNamespace]:
            if scenario == "lookup-error":
                raise RuntimeError("lookup failed")
            if scenario == "missing":
                return
            if legacy and len(queries) == 1:
                return
            for run_id, order, error in [
                ("root", "1", "TimeoutError('model timed out')"),
                ("model-call", "1.2", "TimeoutError('model timed out')"),
                ("failed-model", "1.2.3", "TimeoutError('model timed out')"),
                ("recovered-tool", "1.4", "ValueError('bad tool input')"),
            ]:
                yield SimpleNamespace(id=run_id, dotted_order=prefix + order, error=error)
            if scenario == "ambiguous":
                yield SimpleNamespace(
                    id="recovered-timeout",
                    dotted_order=f"{prefix}1.5",
                    error="TimeoutError('model timed out')",
                )

        return results()

    monkeypatch.setattr(
        ls_utils,
        "_build_langsmith_client",
        lambda: SimpleNamespace(runs=SimpleNamespace(query=query)),
    )

    terminal_error = None if scenario == "no-message" else "model timed out"
    link = await ls_utils.get_langsmith_error_url("thread", "invocation", terminal_error)
    assert link == ls_utils.LangSmithErrorLink(
        f"https://smith.example/o/tenant/projects/p/pid/r/{expected}" if expected else thread_url,
        is_fallback=expected is None,
    )
    assert len(queries) == (
        1 if scenario == "lookup-error" else 2 if legacy or scenario == "missing" else 1
    )
    for field, query_args in zip(("invocation_id", "prepare_run_id"), queries, strict=False):
        assert query_args["project_ids"] == ["pid"]
        assert query_args["has_error"] is True
        assert query_args["min_start_time"] == start
        assert ls_utils._langsmith_metadata_filter("thread_id", "thread") in str(
            query_args["filter"]
        )
        assert ls_utils._langsmith_metadata_filter(field, "invocation") in str(query_args["filter"])


async def test_trace_url_uses_discovered_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://smith.example/api")
    monkeypatch.setattr(ls_utils, "_discover_tenant_id", lambda: "tenant-d")
    monkeypatch.setattr(ls_utils, "resolve_project_id_by_name", _resolver({}, default="pid"))

    assert await ls_utils.get_langsmith_trace_url("t9") == (
        "https://smith.example/o/tenant-d/projects/p/pid/t/t9"
    )


async def test_trace_url_scopes_to_owning_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://smith.example/api/v1")
    monkeypatch.setenv("LANGSMITH_API_KEY", "key")
    monkeypatch.setattr(ls_utils, "_discover_tenant_id", lambda: "tenant-d")
    monkeypatch.setattr(ls_utils, "resolve_project_id_by_name", _resolver({}, default="pid"))
    calls: list[tuple[str, object]] = []

    class _FakeClient:
        async def _arequest_with_retries(self, method: str, url: str, **kwargs: object):
            calls.append((url, kwargs["params"]))
            return SimpleNamespace(json=lambda: {"items": [{"id": "agent-1"}]})

    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: _FakeClient())

    for _ in range(2):
        assert await ls_utils.get_langsmith_trace_url("t9") == (
            "https://smith.example/o/tenant-d/a/agent-1/projects/p/pid/t/t9"
        )
    assert calls == [
        ("https://smith.example/api/v1/agents", {"tracer_session_id": "pid", "page_size": 2})
    ]


@pytest.mark.parametrize(
    ("status", "cached"), [(403, True), (404, True), (429, False), (503, False)]
)
async def test_agent_lookup_caches_only_definitive_client_errors(
    monkeypatch: pytest.MonkeyPatch, status: int, cached: bool
) -> None:
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://smith.example/api/v1")
    monkeypatch.setenv("LANGSMITH_API_KEY", "key")
    calls: list[str] = []

    class _FakeClient:
        async def _arequest_with_retries(self, method: str, url: str, **kwargs: object):
            calls.append(url)
            error = LangSmithError("failed")
            error.__cause__ = Exception()
            error.__cause__.response = SimpleNamespace(status_code=status)  # type: ignore[attr-defined]
            raise error

    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: _FakeClient())

    assert await ls_utils._resolve_project_agent_id("pid") is None
    assert await ls_utils._resolve_project_agent_id("pid") is None
    assert len(calls) == (1 if cached else 2)


async def test_trace_link_uses_the_recorded_project_even_after_configuration_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ROBIN_TRACE_PROJECT_GROUPS", raising=False)
    monkeypatch.setenv("LANGSMITH_TENANT_ID", "workspace")
    # The thread's latest run was routed before the configuration was removed.
    monkeypatch.setattr(
        THREADS, "get", AsyncMock(return_value=SimpleNamespace(runtime="mda", metadata={}))
    )
    latest = AsyncMock(return_value=SimpleNamespace(metadata={TRACE_PROJECT_KEY: "restricted"}))
    monkeypatch.setattr(
        store.RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest)
    )
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", _resolver({"restricted": "project-id"})
    )
    monkeypatch.setattr(ls_utils, "_resolve_project_agent_id", AsyncMock(return_value=None))
    assert (await ls_utils.get_langsmith_trace_url("thread-1") or "").endswith(
        "/o/workspace/projects/p/project-id/t/thread-1"
    )


async def test_trace_links_reuse_the_latest_runs_answer_until_it_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(store.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        THREADS, "get", AsyncMock(return_value=SimpleNamespace(runtime="mda", metadata={}))
    )
    latest = AsyncMock(return_value=SimpleNamespace(metadata={TRACE_PROJECT_KEY: "restricted"}))
    monkeypatch.setattr(
        store.RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest)
    )

    assert await THREADS.trace_project("thread-1", reuse=True) == "restricted"
    assert await THREADS.trace_project("thread-1", reuse=True) == "restricted"
    assert latest.await_count == 1
    # Once it expires, a routing change shows up on the next read.
    latest.return_value = SimpleNamespace(metadata={})
    clock[0] += store._TRACE_PROJECT_TTL_SECONDS
    assert await THREADS.trace_project("thread-1", reuse=True) == default_trace_project()
    assert latest.await_count == 2


async def test_feedback_reads_the_trace_project_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        THREADS, "get", AsyncMock(return_value=SimpleNamespace(runtime="mda", metadata={}))
    )
    latest = AsyncMock(return_value=SimpleNamespace(metadata={TRACE_PROJECT_KEY: "old"}))
    monkeypatch.setattr(
        store.RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest)
    )
    assert await THREADS.trace_project("thread-1", reuse=True) == "old"

    latest.return_value = SimpleNamespace(metadata={TRACE_PROJECT_KEY: "restricted"})
    assert await THREADS.trace_project("thread-1") == "restricted"


async def test_a_thread_with_no_run_yet_is_not_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A link built before a routed thread's first run must not keep the default project."""
    monkeypatch.setattr(
        THREADS, "get", AsyncMock(return_value=SimpleNamespace(runtime="mda", metadata={}))
    )
    latest = AsyncMock(return_value=None)
    monkeypatch.setattr(
        store.RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest)
    )
    assert await THREADS.trace_project("thread-1", reuse=True) == default_trace_project()

    latest.return_value = SimpleNamespace(metadata={TRACE_PROJECT_KEY: "restricted"})
    assert await THREADS.trace_project("thread-1", reuse=True) == "restricted"


async def test_trace_project_reads_again_after_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        THREADS, "get", AsyncMock(return_value=SimpleNamespace(runtime="mda", metadata={}))
    )
    latest = AsyncMock(
        side_effect=[
            RuntimeError("runtime down"),
            SimpleNamespace(metadata={TRACE_PROJECT_KEY: "restricted"}),
        ]
    )
    monkeypatch.setattr(
        store.RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest)
    )

    assert await THREADS.trace_project("thread-1", reuse=True) == default_trace_project()
    assert await THREADS.trace_project("thread-1", reuse=True) == "restricted"


@pytest.mark.parametrize(
    ("run", "expected_session"),
    [
        ({"metadata": {TRACE_PROJECT_KEY: "routed"}}, "routed-id"),
        ({"metadata": {}}, "default-id"),
        (None, None),
        ("unreachable", None),
    ],
)
async def test_feedback_names_the_project_of_the_run_on_its_thread(
    monkeypatch: pytest.MonkeyPatch,
    run: dict[str, object] | str | None,
    expected_session: str | None,
) -> None:
    from openswe.threads import runtimes

    async def get_run(thread_id: str, run_id: str) -> SimpleNamespace | None:
        assert (thread_id, run_id) == ("thread-1", "run-1")
        if run == "unreachable":
            raise LangSmithError("MDA is unreachable")
        return None if run is None else SimpleNamespace(**run)

    async def runtime_of(_self: object, thread_id: str) -> SimpleNamespace:
        assert thread_id == "thread-1"
        return SimpleNamespace(run=get_run)

    created = AsyncMock()
    monkeypatch.setattr(runtimes.Runtimes, "mda_runtime_of", runtime_of)
    monkeypatch.setattr(ls_utils, "_build_langsmith_feedback_clients", lambda: (("key", "url"),))
    monkeypatch.setattr(
        ls_utils,
        "async_langsmith_client",
        lambda *_: SimpleNamespace(create_feedback=created),
    )
    monkeypatch.setattr(ls_utils, "resolve_project_id_by_name", _resolver({"routed": "routed-id"}))
    monkeypatch.setattr(ls_utils, "default_trace_project_id", AsyncMock(return_value="default-id"))

    assert await ls_utils.create_langsmith_feedback("run-1", "key", thread_id="thread-1", score=1)

    assert created.await_args is not None
    assert created.await_args.kwargs["session_id"] == expected_session
