import pytest

from openswe.utils.dashboard_links import (
    DashboardLinks,
    dashboard_base_url,
    dashboard_plan_url,
    dashboard_review_pr_url,
    dashboard_review_url,
    dashboard_thread_id,
    dashboard_thread_url,
)


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ("thread-1", "thread-1"),
        (" b8d7d0b0-c1e3-5ded-bcc3-ef8254a34f2b ", "b8d7d0b0-c1e3-5ded-bcc3-ef8254a34f2b"),
        (
            "https://dev.open-swe.langchain.dev/agents/b8d7d0b0-c1e3-5ded-bcc3-ef8254a34f2b",
            "b8d7d0b0-c1e3-5ded-bcc3-ef8254a34f2b",
        ),
        (
            "<https://dev.open-swe.langchain.dev/agents/thread-1|Open in Robin>",
            "thread-1",
        ),
        ("https://openswe.example/agents/thread%20one/plan?comment=1#section", "thread one"),
    ],
)
def test_dashboard_thread_id_accepts_ids_and_dashboard_urls(
    locator: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dev.open-swe.langchain.dev")
    monkeypatch.setenv("DASHBOARD_ALLOWED_ORIGINS", "https://openswe.example")
    assert dashboard_thread_id(locator) == expected


@pytest.mark.parametrize(
    "locator",
    [
        "",
        "/agents/thread-1",
        "https://openswe.example/agents",
        "https://openswe.example/agents/thread-1/extra",
        "https://openswe.example/agents/reviews/org/repo/1",
        "https://user@example.com/agents/thread-1",
        "ftp://openswe.example/agents/thread-1",
        "https://openswe.example/agents/thread%2Fchild",
        "https://openswe.example/agents/thread%ZZ",
        "https://evil.example/agents/thread-1",
    ],
)
def test_dashboard_thread_id_rejects_invalid_locators(
    locator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://openswe.example")
    assert dashboard_thread_id(locator) is None


@pytest.mark.parametrize(
    "locator",
    [
        "https://openswe.example/reviews/Org/repo.js/pull/12",
        "https://openswe.example/reviews/Org/repo.js/pull/12/",
        "https://openswe.example/reviews/Org/repo.js/pull/12?tab=changes#files",
        "https://openswe.example/agents/reviews/Org/repo.js/12",
        "https://openswe.example/agents/reviews?pr=Org%2Frepo.js%2312",
    ],
)
def test_dashboard_review_pr_url_accepts_clean_and_legacy_review_urls(
    locator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://openswe.example")
    expected = "https://github.com/Org/repo.js/pull/12" if "?pr=" not in locator else None
    assert dashboard_review_pr_url(locator) == expected


def test_dashboard_review_url_is_the_clean_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://openswe.example")
    url = dashboard_review_url("Org", "repo.js", 12)
    assert url == "https://openswe.example/reviews/Org/repo.js/pull/12"
    assert dashboard_review_pr_url(url) == "https://github.com/Org/repo.js/pull/12"


@pytest.mark.parametrize(
    "locator",
    [
        "https://openswe.example/reviews/org/repo/12",
        "https://openswe.example/reviews/org/repo/issues/12",
        "https://openswe.example/reviews/org/repo/pull/0",
        "https://openswe.example/reviews/org/repo/pull/abc",
        "https://evil.example/reviews/org/repo/pull/12",
        "https://user@openswe.example/reviews/org/repo/pull/12",
    ],
)
def test_dashboard_review_pr_url_rejects_other_urls(
    locator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://openswe.example")
    assert dashboard_review_pr_url(locator) is None


def test_links_open_robin_in_langsmith_and_parse_back(monkeypatch: pytest.MonkeyPatch) -> None:
    mount = "https://smith.example/o/ws-1/robin"
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.example")
    monkeypatch.setenv("DASHBOARD_ALLOWED_ORIGINS", "https://smith.example")
    monkeypatch.setenv("DASHBOARD_LINK_BASE_URL", f"{mount}/")

    thread = dashboard_thread_url("thread-1")
    review = dashboard_review_url("Org", "repo.js", 12)
    assert thread == f"{mount}/agents/thread-1"
    assert dashboard_plan_url("thread-1") == f"{mount}/agents/thread-1/plan"
    assert review == f"{mount}/reviews/Org/repo.js/pull/12"
    assert dashboard_base_url() == "https://robin.example"

    assert dashboard_thread_id(f"<{thread}|Open in Robin>") == "thread-1"
    assert dashboard_thread_id("https://robin.example/agents/thread-2") == "thread-2"
    assert dashboard_review_pr_url(review or "") == "https://github.com/Org/repo.js/pull/12"
    assert DashboardLinks.route(f"{mount}?tab=1") == "/?tab=1"
    for elsewhere in (
        "https://smith.example/agents/thread-1",
        "https://smith.example/o/ws-1/projects/agents/thread-1",
        "https://smith.example/o/ws-1/robinx/agents/thread-1",
    ):
        assert dashboard_thread_id(elsewhere) is None
