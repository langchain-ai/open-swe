"""Bounded recovery proposals; only the controller may bind their thread or execute them."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openswe.github.http import RepoClient
from openswe.github.queue import NativeEntry, NativeQueueSnapshot
from openswe.merge_queue.git import SHA

_DEFAULT_CONFLICT_REPAIR_REPOSITORIES = frozenset({"langchain-ai/langchainplus"})


class RecoverySettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: str = Field(pattern=r"^[CG][A-Z0-9]+$")
    operator_id: UUID
    repair_conflicts: bool | None = Field(default=None, exclude_if=lambda value: value is None)

    def repairs_conflicts(self, repository: str) -> bool:
        if self.repair_conflicts is not None:
            return self.repair_conflicts
        return repository.lower() in _DEFAULT_CONFLICT_REPAIR_REPOSITORIES

    def same_binding_as(self, other: RecoverySettings | None) -> bool:
        return other is not None and (self.channel_id, self.operator_id) == (
            other.channel_id,
            other.operator_id,
        )


class RecoveryThread(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    settings: RecoverySettings
    thread_id: str
    thread_ts: str | None = None
    delivered: str | None = None
    notices: dict[str, str] = Field(default_factory=dict)
    followup_minutes: int = Field(default=15, ge=1, le=60)
    settled: bool = False


class RecoveryMember(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entry_id: str = Field(min_length=1, max_length=256)
    number: int = Field(strict=True, gt=0)
    head_sha: SHA

    async def matches(self, entry: NativeEntry) -> bool:
        return (self.entry_id, self.number, self.head_sha) == (
            entry.id,
            entry.pull.number,
            entry.pull.head_sha,
        )


class WatchdogEscalation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    member: RecoveryMember
    evidence: str = Field(min_length=1, max_length=1200)
    suggested_action: str = Field(min_length=1, max_length=600)


class ValidationCancellation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    batch_id: UUID
    attempt_id: UUID
    run_id: int = Field(strict=True, gt=0)
    reason: str = Field(min_length=1, max_length=2000)


class RecoveryProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request_key: UUID
    batch_id: UUID
    attempt_id: UUID
    candidate_sha: SHA
    action: Literal["retry", "defer", "pause", "escalate", "except_tests"]
    reason: str = Field(min_length=1, max_length=4000)
    suggested_fix: str = Field(default="", max_length=2000)
    member: RecoveryMember | None = None
    additional_members: tuple[RecoveryMember, ...] = Field(
        default=(), max_length=99, exclude_if=lambda value: not value
    )
    evidence: str = Field(default="", max_length=2000, exclude_if=lambda value: not value)
    tests: tuple[Annotated[str, Field(min_length=1, max_length=500)], ...] = Field(
        default=(), max_length=20
    )
    responsible_login: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_-]*$")

    @model_validator(mode="after")
    def member_required_only_for_deferral(self) -> Self:
        if (self.action == "defer") != (self.member is not None):
            raise ValueError("Only deferral requires an exact queue member")
        if self.additional_members and self.member is None:
            raise ValueError("Additional deferrals require a primary member")
        members = (self.member, *self.additional_members) if self.member else ()
        if len({m.entry_id for m in members}) != len(members) or len(
            {m.number for m in members}
        ) != len(members):
            raise ValueError("Deferral members must be distinct")
        if (self.action == "except_tests") != bool(self.tests):
            raise ValueError("Only workflow exceptions require affected tests, jobs, or steps")
        return self

    async def targets(self) -> tuple[RecoveryMember, ...]:
        return (self.member, *self.additional_members) if self.member else ()


class QuarantineTestIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    service: str = Field(min_length=1, max_length=200)
    module_path: str = Field(min_length=1, max_length=2000)
    test_qualname: str = Field(min_length=1, max_length=2000)
    env_label: str | None = Field(default=None, min_length=1, max_length=200)


class QuarantineFailedRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    ci_run_id: str = Field(
        pattern=r"^[0-9]+(?:-[a-zA-Z0-9_.-]+)?$",
        max_length=200,
        description="GitHub run ID with the exact CI report suffix for shard or isolated jobs, if applicable",
    )
    ci_run_attempt: int = Field(ge=1, le=2**31 - 1)
    ci_job_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    commit_sha: SHA
    env_label: str | None = Field(default=None, min_length=1, max_length=200)
    failure_message: str | None = Field(default=None, min_length=1, max_length=4000)


class RecoveryQuarantine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    batch_id: UUID
    attempt_id: UUID
    candidate_sha: SHA
    reason: str = Field(min_length=1, max_length=2000)
    test_identity_id: UUID | None = None
    test: QuarantineTestIdentity | None = None
    failed_run: QuarantineFailedRun | None = None

    @model_validator(mode="after")
    def single_identity(self) -> Self:
        if (self.test_identity_id is None) == (self.test is None):
            raise ValueError("Provide exactly one Homebase test identity")
        return self


class RecoveryDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["native-recovery"] = "native-recovery"
    proposal: RecoveryProposal
    thread_id: str
    members: tuple[RecoveryMember, ...]
    generation: str | None
    status: Literal["pending", "applying", "applied", "escalated", "superseded"]
    detail: str = ""

    async def check_dependencies(self, repo: RepoClient, snapshot: NativeQueueSnapshot) -> None:
        """Shared unmerged ancestry makes automatic removal unsafe, including later arrivals."""
        members = await self.proposal.targets()
        if snapshot.queue is None:
            raise ValueError("Native queue disappeared")
        removed = {member.entry_id for member in members}
        ancestors = {snapshot.main_sha}
        for member in members:
            for entry in snapshot.queue.entries.nodes:
                if entry.id in removed:
                    continue
                common = await repo.merge_base(member.head_sha, entry.pull.head_sha)
                if common not in ancestors:
                    if await repo.merge_base(common, snapshot.main_sha) != common:
                        raise ValueError(
                            "PRs share unmerged commits; operator must resolve dependencies"
                        )
                    ancestors.add(common)
