"""LangSmith's audit envelope adapted to Open SWE identities."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal, TypedDict
from uuid import UUID, uuid7

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, field_serializer
from sqlalchemy import String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from openswe.database.orm import Base
from openswe.expedited_review.eligibility import ExcludedHunk, Exclusion

# A value shown as itself (a toggle, a number, an option of a fixed set) or redacted.
AuditedSettingValue = bool | int | float | str | None


class SettingsChange(TypedDict):
    before: AuditedSettingValue
    after: AuditedSettingValue


class ExpeditedExclusions(BaseModel):
    """What an expedited card left off as qualifying under the target repo's auto-approve rules."""

    model_config = ConfigDict(extra="forbid")

    pull_request_id: UUID | None = None
    base_sha: str
    head_sha: str
    approvals_md_sha256: str
    requested: list[Exclusion]
    hunks: list[ExcludedHunk] = Field(default_factory=list)


class AuditLogEnrichments(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source: Literal["http", "tool"] = "http"
    actor_kind: Literal["person", "api_key", "github_actions", "agent"] | None = None
    actor_login: str | None = None
    request_method: str | None = None
    request_path: str | None = None
    response_status_code: int | None = None
    resource_ids: list[str] = Field(default_factory=list)
    thread_id: str | None = None
    run_id: str | None = None
    delegated_from_sandbox_id: str | None = None
    settings_scope: Literal["instance", "workspace", "execution", "personal"] | None = None
    settings_changes: dict[str, SettingsChange] | None = None
    expedited_exclusions: ExpeditedExclusions | None = None

    @field_serializer("settings_changes")
    def _serialize_settings_changes(
        self, changes: dict[str, SettingsChange] | None
    ) -> dict[str, dict[Literal["before", "after"], AuditedSettingValue]] | None:
        """Preserve null overrides even when the envelope excludes absent metadata."""
        if changes is None:
            return None
        return {
            field: {"before": change["before"], "after": change["after"]}
            for field, change in changes.items()
        }


class AuditLog(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(default_factory=uuid7)
    request_time: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    operation_name: str = Field(max_length=128)
    operation_succeeded: bool | None = None
    api_key_id: str | None = None
    user_id: UUID | None = None
    enrichments: AuditLogEnrichments = Field(default_factory=AuditLogEnrichments)

    async def record_personal_flags(
        self, user_id: UUID, before: Mapping[str, object], after: Mapping[str, object]
    ) -> None:
        """Retain only boolean personal flags, never other profile or preference values."""
        self.enrichments.settings_scope = "personal"
        changes = self.enrichments.settings_changes
        if changes is None:
            changes = self.enrichments.settings_changes = {}
        for field in (
            "concierge_mode",
            "baby_sit_on_auto_merge",
            "experimental_proactivity",
            "experimental_background_callbacks",
            "experimental_side_chat",
            "experimental_user_files",
            "experimental_auto_fix",
        ):
            old, new = before.get(field), after.get(field)
            if (
                old != new
                and (old is None or isinstance(old, bool))
                and (new is None or isinstance(new, bool))
            ):
                changes[field] = {"before": old, "after": new}
        if str(user_id) not in self.enrichments.resource_ids:
            self.enrichments.resource_ids.append(str(user_id))

    async def enrich_tool(self) -> None:
        from openswe.sandboxes.state import SANDBOX_BACKENDS
        from openswe.tools.access import direct_user_run
        from openswe.tools.admin_gate import configurable
        from openswe.users import User

        cfg = configurable()
        self.enrichments.thread_id = cfg.thread_id
        self.enrichments.run_id = cfg.run_id or None
        backend = SANDBOX_BACKENDS.get(cfg.thread_id) if cfg.thread_id else None
        if backend is not None and backend.has_backend:
            self.enrichments.delegated_from_sandbox_id = backend.id
        if not direct_user_run(cfg) and not cfg.mcp_caller:
            return
        self.enrichments.actor_login = cfg.github_login
        user = (
            await User.get(UUID(cfg.user_id))
            if cfg.user_id
            else await User.for_identity("github", cfg.github_user_id)
            if cfg.github_user_id
            else await User.for_login("github", cfg.github_login)
            if cfg.github_login
            else await User.for_identity("slack", cfg.slack_thread.triggering_user_id)
            if cfg.slack_thread and cfg.slack_thread.triggering_user_id
            else None
        )
        if user is not None:
            self.user_id = user.id
            self.enrichments.actor_login = user.github_login or None


class AuditLogRow(Base):
    __tablename__ = "audit_logs"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    request_time: Mapped[datetime]
    operation_name: Mapped[str] = mapped_column(String(128))
    operation_succeeded: Mapped[bool | None]
    api_key_id: Mapped[str | None]
    user_id: Mapped[UUID | None]
    enrichments: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)


class AuditLogsCursor(BaseModel):
    request_time: AwareDatetime
    id: UUID


class AuditLogsPage(BaseModel):
    items: list[AuditLog]
    cursor: str | None
