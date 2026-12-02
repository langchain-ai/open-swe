"""Resolve personal integration access and PR authorship within saved thread scope.

The rules live on ``RunAuth`` (``openswe.run_auth``); these names keep their callers.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from openswe.routing.store import INTEGRATIONS as INTEGRATIONS
from openswe.run_auth import RunAuth
from openswe.run_config import RunConfig


async def _thread_scope(
    config: Mapping[str, Any] | None = None, *, thread_id: str | None = None
) -> tuple[RunConfig, dict[str, Any]]:
    cfg = RunConfig.from_config(config) if config is not None else RunConfig.from_runtime()
    return cfg, await RunAuth.of(cfg, thread_id=thread_id).thread_scope()


def private_owner_login(cfg: RunConfig, metadata: Mapping[str, Any]) -> str | None:
    """The run's actor when this is a private thread they own, else None."""
    return RunAuth.of(cfg).private_owner(metadata)


async def private_credential_login(
    config: Mapping[str, Any] | None = None, *, thread_id: str | None = None
) -> str | None:
    """Personal integrations require the saved private owner to start the run."""
    return await RunAuth.from_config(config, thread_id=thread_id).private_credential_login()


@dataclass(frozen=True)
class GitHubCredentialScope:
    """GitHub acts as the verified private owner, or as the GitHub App."""

    login: str | None

    @property
    def kind(self) -> Literal["personal", "system"]:
        return "personal" if self.login is not None else "system"

    @classmethod
    async def is_public_listening_channel(cls, config: Mapping[str, Any] | None = None) -> bool:
        _, metadata = await _thread_scope(config)
        return await RunAuth.is_public_listening_channel(metadata)

    @classmethod
    async def for_thread(
        cls, config: Mapping[str, object] | None = None, *, thread_id: str | None = None
    ) -> GitHubCredentialScope:
        return cls(await private_credential_login(config, thread_id=thread_id))


async def pr_author_login(*, for_creation: bool = False) -> str | None:
    """Resolve the authorized author for this pull request."""
    return await RunAuth.from_config().pr_author_login(for_creation=for_creation)
