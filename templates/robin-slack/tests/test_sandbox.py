from typing import cast

from managed_deepagents import define_sandbox
from managed_deepagents.sandbox import ConnectionHeader, ProxyConfig, ProxyRule
from standalone.sandbox import with_github


def test_the_sandbox_reaches_github_as_the_deployments_app() -> None:
    sandbox = with_github(define_sandbox(default_timeout=10))
    proxy = cast("ProxyConfig", sandbox.options["proxy_config"])
    got = []
    for rule in cast("list[ProxyRule]", proxy["rules"]):
        [header] = rule["headers"]
        value = header["value"]
        assert isinstance(value, ConnectionHeader)
        assert getattr(value.connection, "provider", None) == "github"
        got.append((rule["match_hosts"][0], value.format))
    assert got == [("api.github.com", "bearer"), ("github.com", "basic")]
    assert sandbox.options["default_timeout"] == 10
