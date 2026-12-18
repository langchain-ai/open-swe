import pytest

from openswe.connections.hosts import BuiltinHosts, EnvPlaceholders, HostPattern


def test_wildcard_matches_subdomains_only() -> None:
    pattern = HostPattern.parse("*.googleapis.com")
    assert pattern.matches("a.b.googleapis.com")
    assert pattern.matches("GMAIL.googleapis.com.")
    assert not pattern.matches("googleapis.com")
    assert not pattern.matches("evilgoogleapis.com")
    assert not pattern.matches(".googleapis.com")
    assert not pattern.matches("a..googleapis.com")


def test_exact_matches_only_that_host() -> None:
    pattern = HostPattern.parse("API.Linear.app.")
    assert pattern == "api.linear.app"
    assert pattern.matches("api.linear.app.")
    assert not pattern.matches("x.api.linear.app")


def test_refuses_public_suffix_wildcards() -> None:
    for raw in ("*.com", "*.co.uk", "*.uk", "*.internal"):
        with pytest.raises(ValueError, match="public suffix"):
            HostPattern.parse(raw)
    assert HostPattern.parse("*.googleapis.com") == "*.googleapis.com"
    assert HostPattern.parse("*.my.salesforce.com") == "*.my.salesforce.com"


@pytest.mark.parametrize(
    "raw",
    [
        "https://api.linear.app",
        "api.linear.app/v1",
        "api.linear.app:443",
        "api linear.app",
        "*",
        "*.",
        "a.*.com",
        "*.*.googleapis.com",
        "foo*.googleapis.com",
        "a..b.com",
        "my_host.example.com",
        "-a.example.com",
        "a-.example.com",
        "*.-a.example.com",
        f"{'a' * 64}.example.com",
        f"{'a.' * 126}example.com",
        "",
    ],
)
def test_refuses_urls_ports_and_stray_stars(raw: str) -> None:
    with pytest.raises(ValueError):
        HostPattern.parse(raw)


def test_specificity_orders_exact_before_wildcard() -> None:
    patterns = [
        HostPattern.parse("*.googleapis.com"),
        HostPattern.parse("*.a.googleapis.com"),
        HostPattern.parse("gmail.googleapis.com"),
        HostPattern.parse("googleapis.com"),
    ]
    ordered = sorted(patterns, key=lambda p: p.specificity, reverse=True)
    assert ordered == [
        "gmail.googleapis.com",
        "googleapis.com",
        "*.a.googleapis.com",
        "*.googleapis.com",
    ]


def test_builtin_hosts() -> None:
    linear = BuiltinHosts.of("langsmith-linear")
    assert linear is not None
    assert linear.hosts == ("api.linear.app",)
    assert linear.env_var == "LINEAR_API_KEY"
    assert (linear.header, linear.scheme) == ("Authorization", "Bearer")
    salesforce = BuiltinHosts.of("langsmith-salesforce")
    assert salesforce is not None
    assert salesforce.hosts == ("*.my.salesforce.com",)
    modal = BuiltinHosts.of("modal")
    assert modal is not None
    assert modal.hosts == ("api.modal.com",)
    assert (modal.header, modal.scheme, modal.env_var) == (
        "x-modal-access-token",
        "",
        "MODAL_ACCESS_TOKEN",
    )
    assert BuiltinHosts.of("langsmith-slack") is None
    assert BuiltinHosts.of("langsmith-github") is None


def test_env_placeholders_follow_matching_hosts() -> None:
    hosts = [HostPattern.parse("*.linear.app"), HostPattern.parse("api.notion.com")]
    assert EnvPlaceholders.for_hosts(hosts) == {
        "LINEAR_API_KEY": "proxy-injected",
        "NOTION_API_TOKEN": "proxy-injected",
    }
    assert EnvPlaceholders.for_hosts([HostPattern.parse("graph.microsoft.com")]) == {}
