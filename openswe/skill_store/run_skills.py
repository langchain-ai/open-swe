"""Personal skill authority from the saved private thread, never caller-supplied context."""

import logging
from collections.abc import Mapping
from typing import Self
from uuid import UUID

from runtime_api.skills import RunSkills

from openswe.run_auth import RunAuth
from openswe.run_config import RunConfig
from openswe.sandboxes.personal_access import AUTOMATION_INPUT_KEY, CREATOR_INPUT
from openswe.skill_store.store import HubSkills
from openswe.source_context import SourceContext
from openswe.trace_metadata import RunOrigin
from openswe.users.models import User
from openswe.utils.json_types import thread_metadata
from openswe.utils.thread_reads import read_thread

logger = logging.getLogger(__name__)


class RunSkillStores:
    def __init__(self, owner: UUID | None) -> None:
        self.owner = owner

    @staticmethod
    def _automation_owner(cfg: RunConfig, metadata: Mapping[str, object]) -> UUID | None:
        if (
            cfg.source != "schedule"
            or not cfg.schedule_id
            or not cfg.automation_invocation_id
            or cfg.automation_invocation_id != cfg.invocation_id
            or metadata.get("schedule_id") != cfg.schedule_id
            or metadata.get("source") != "schedule"
            or metadata.get("automation_has_attached_skill") is True
            or metadata.get("owner_type") != "user"
            or metadata.get(AUTOMATION_INPUT_KEY) != CREATOR_INPUT
        ):
            return None
        auth = RunAuth.current(cfg)
        if auth is None or auth.owner is None or (owner := auth.owner.user_id) is None:
            return None
        if not (
            str(owner)
            == auth.acting_user_id
            == auth.person.user_id
            == metadata.get("owner_user_id")
            == metadata.get("automation_creator_user_id")
        ):
            return None
        return owner

    @classmethod
    async def for_run(cls, config: Mapping[str, object]) -> Self:
        try:
            cfg = RunConfig.from_config(config)
            if not cfg.thread_id:
                return cls(None)
            metadata = thread_metadata(await read_thread(cfg.thread_id))
            slack = SourceContext.from_metadata(metadata).slack_thread
            if (
                metadata.get("visibility") != "private"
                or metadata.get("owner_type") not in (None, "user")
                or (slack is not None and not slack.is_dm)
                or (cfg.slack_thread is not None and not cfg.slack_thread.is_dm)
            ):
                return cls(None)
            if (
                cfg.unattended
                or metadata.get("schedule_id")
                or metadata.get("source") == "schedule"
            ):
                return cls(cls._automation_owner(cfg, metadata))
            if (
                cfg.origin
                not in {
                    None,
                    RunOrigin.DASHBOARD,
                    RunOrigin.SLACK,
                    RunOrigin.CLAUDE_CODE,
                    RunOrigin.API,
                }
                or cfg.source
                not in {
                    None,
                    "dashboard",
                    "slack",
                    "web",
                    "claude_code",
                    "api",
                    "cli",
                    "mcp",
                    "desktop",
                }
                or metadata.get("source") in {"github", "linear", "incidents_agent"}
            ):
                return cls(None)
            auth = RunAuth.of(cfg)
            login = auth.private_owner(metadata)
            if not login:
                return cls(None)
            user = (
                await User.get(UUID(login.removeprefix("user:")))
                if login.startswith("user:")
                else await User.for_login("github", login)
            )
            if user is None or (
                auth.person.user_id is not None and str(user.id) != auth.person.user_id
            ):
                return cls(None)
            return cls(user.id)
        except Exception:
            logger.exception("Cannot resolve thread scope; omitting personal skills")
            return cls(None)

    async def listed(self) -> RunSkills:
        return RunSkills(
            organization_repo=HubSkills.repo(),
            personal_repo=None if self.owner is None else HubSkills.repo(self.owner),
        )
