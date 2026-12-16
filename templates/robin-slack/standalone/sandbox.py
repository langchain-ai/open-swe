"""The thread sandbox's way to private repositories: the deployment's own GitHub App."""

from dataclasses import replace
from typing import Final

from managed_deepagents import basic, bearer, github
from managed_deepagents.sandbox import ProxyConfig, SandboxDefinition, normalize_sandbox_options

_APP_TOKEN: Final = github.installation_token_ref()
GITHUB_PROXY: Final[ProxyConfig] = {
    "rules": [
        {
            "name": "github-api",
            "match_hosts": ["api.github.com"],
            "headers": [{"name": "Authorization", "value": bearer(_APP_TOKEN)}],
        },
        {
            "name": "github-git",
            "match_hosts": ["github.com"],
            "headers": [{"name": "Authorization", "value": basic("x-access-token", _APP_TOKEN)}],
        },
    ]
}


def with_github(sandbox: SandboxDefinition) -> SandboxDefinition:
    """``sandbox`` whose requests to GitHub carry the App's token."""
    options = {**sandbox.options, "proxy_config": GITHUB_PROXY}
    return replace(sandbox, options=normalize_sandbox_options(options))
