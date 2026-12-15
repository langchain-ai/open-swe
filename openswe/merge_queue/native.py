"""Validate selected GitHub candidates; GitHub alone constructs and lands them."""

import asyncio
import hashlib
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import httpx2
from pydantic import BaseModel, Field

from openswe.github.http import RepoClient
from openswe.github.queue import NativeQueueSnapshot
from openswe.jobs import queue as jobs
from openswe.merge_queue.admission import QueuePolicy
from openswe.merge_queue.configuration import QueueConfiguration
from openswe.merge_queue.dispatch import (
    CandidateAcceptance,
    ConflictRemoval,
    ConflictRemovalResult,
    DispatchEnvelope,
    DispatchGateway,
    DispatchRejected,
    WorkflowPolicyMismatch,
)
from openswe.merge_queue.models import Batch, Lease
from openswe.merge_queue.runtime import JOB_KIND, ConflictSource, QueueJob
from openswe.merge_queue.store import (
    NATIVE_BUILD_GRACE,
    LeaseLost,
    MergeQueue,
    NativeSelection,
    NativeWork,
)
from openswe.merge_queue.validation import (
    FailedValidation,
    InvalidValidation,
    OutdatedWorkflowRun,
    ValidationEvidence,
)
from openswe.merge_queue.validation_contract import WORKFLOW

logger = logging.getLogger(__name__)
_SQUASH_WARMUP_SECONDS = 60
_RECONCILE_LEASE = timedelta(seconds=60)
_LEASE_POLL_SECONDS = 1.0


class NativeRules(BaseModel):
    merge_method: str
    grouping_strategy: str
    max_entries_to_build: int = Field(gt=0)
    max_entries_to_merge: int = Field(gt=0)
    min_entries_to_merge: int = Field(gt=0)
    check_response_timeout_minutes: int = Field(gt=0)


class NativeQueueRuntime:
    def __init__(
        self,
        queue_id: UUID,
        repository_id: int,
        open_repo: Callable[[MergeQueue], AbstractAsyncContextManager[RepoClient]],
        *,
        config: QueueConfiguration | None = None,
        dispatcher: DispatchGateway | None = None,
    ):
        self.queue_id, self.repository_id, self.open_repo = queue_id, repository_id, open_repo
        self.config, self.dispatcher = config, dispatcher

    async def _snapshot(
        self, repo: RepoClient, queue: MergeQueue, *, proof_prefix: int | None = None
    ) -> NativeQueueSnapshot:
        return await repo.native_queue(
            queue.target_branch,
            squash_timeout=5,
            proof_prefix=proof_prefix,
            include_enqueue_events=bool(
                self.config
                and self.config.recovery
                and self.config.recovery.repairs_conflicts(self.config.repository)
            ),
        )

    async def _timeout(self, repo: RepoClient, policy: QueuePolicy | None = None) -> int:
        config = self.config
        assert config is not None and config.check_app_id is not None
        rules = await repo.branch_rules("main")
        queues = [
            NativeRules.model_validate(rule["parameters"])
            for rule in rules
            if rule["type"] == "merge_queue"
        ]
        gates = [
            check
            for rule in rules
            if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
            if check["context"] == "merge-queue"
        ]
        if (
            len(queues) != 1
            or not gates
            or any(check.get("integration_id") != config.check_app_id for check in gates)
        ):
            raise ValueError("Native queue must require the trusted merge-queue check")
        rule = queues[0]
        policy = policy or config.policy
        validation = policy.validation
        assert validation is not None
        timeout = rule.check_response_timeout_minutes * 60
        if (
            rule.merge_method not in {"MERGE", "SQUASH"}
            or rule.grouping_strategy != "HEADGREEN"
            or rule.min_entries_to_merge != 1
            or policy.max_batch_size > min(rule.max_entries_to_build, rule.max_entries_to_merge)
            or policy.collection_seconds + validation.deadline_seconds + 30 >= timeout
        ):
            raise ValueError("Native queue limits cannot support this batch size and time budget")
        return timeout

    async def _validate(
        self, queue: MergeQueue, repo: RepoClient, snapshot: NativeQueueSnapshot, lease: Lease
    ) -> None:
        config, dispatcher = self.config, self.dispatcher
        assert config is not None and dispatcher is not None
        revision = config.workflow_policy_revision if config.sync_workflow_policy else None
        workflow_digest = config.workflow_digest if config.sync_workflow_policy else None
        trust = config.native_trust
        history = await queue.native_validation_history(lease)
        previous = history[0] if history else None
        batch = previous.batch if previous else await queue.active_native_batch(lease)
        for work in history:
            if work.attempt.state == "succeeded" and snapshot.main_sha != work.request.workflow_sha:
                landed = False
                for candidate_sha in (*work.accepted_candidates, work.request.candidate_sha):
                    if await repo.merge_base(candidate_sha, snapshot.main_sha) == candidate_sha:
                        await queue.record_native_landing(work, lease)
                        previous, batch, landed = None, None, True
                        break
                if landed:
                    break
        policy = (
            QueuePolicy.model_validate(batch.policy["policy"])
            if batch is not None and batch.policy.get("trust") == trust
            else config.policy
        )
        timeout = await self._timeout(repo, policy)
        assert policy.validation is not None
        if policy.validation.suite == "services":
            actual_digest = await repo.validation_source_digest(snapshot.main_sha)
        else:
            workflow = await repo.raw_file(f".github/workflows/{WORKFLOW}", snapshot.main_sha)
            actual_digest = hashlib.sha256(workflow).hexdigest() if workflow is not None else None
        if config.workflow_digest is not None and actual_digest != config.workflow_digest:
            raise ValueError("Queue workflow changed")
        main_advance = await self._validation_advance_from(repo, snapshot, batch) if batch else None
        work = await queue.prepare_native_validation(
            snapshot,
            timeout,
            lease,
            policy=config.policy,
            trust=trust,
            allow_main_advance=config.allow_main_advance,
            main_advance_from=main_advance,
            equivalent_candidates=await self._equivalent_candidates(
                repo, snapshot, previous, main_advance
            ),
            recovery_enabled=config.recovery is not None,
            allow_test_exceptions=config.allow_test_exceptions,
        )
        if work is None:
            return
        if work.dispatch:
            if config.sync_workflow_policy and not work.rerun:
                await queue.record_evidence(
                    work.attempt.id,
                    "workflow-policy",
                    {
                        "revision": revision,
                        "digest": workflow_digest,
                    },
                    lease,
                )
            await queue.renew(lease, timedelta(seconds=60))
            if not work.rerun:
                from openswe.merge_queue.advisory import AdvisoryWatch

                await AdvisoryWatch.schedule(
                    config, work.request, dispatch_deferred=work.dispatch_deferred
                )
                await queue.record_native_dispatch(work, lease)
            try:
                # The saved intent authorizes tests, not merging. Do not hold database
                # locks during dispatch; publication below rechecks current authority.
                await dispatcher.dispatch(
                    work.request,
                    work.attempt.deadline,
                    workflow_policy_revision=revision,
                    workflow_digest=workflow_digest,
                    members=work.members,
                    rerun=work.rerun,
                )
            except WorkflowPolicyMismatch:
                if work.rerun:
                    await queue.abandon_rerun(work, lease)
                    return
                logger.info(
                    "Queue dispatch deferred until gateway policy agrees",
                    extra={"attempt_id": str(work.attempt.id)},
                )
                await queue.record_evidence(work.attempt.id, "dispatch-policy-deferred", {}, lease)
                return
            except DispatchRejected as exc:
                if work.rerun:
                    await queue.abandon_rerun(work, lease)
                    return
                if (
                    work.request.coverage_source_attempt_id is not None
                    and exc.status in {422, 503}
                    and await queue.fallback_to_full_validation(work, lease, status=exc.status)
                ):
                    return
                if exc.status == 409 and await self._discard_outdated_dispatch(
                    queue, repo, work, lease
                ):
                    return
                await queue.record_evidence(
                    work.attempt.id, "dispatch-rejected", {"status": exc.status}, lease
                )
                await queue.finish_native_validation(
                    work, {"error": str(exc)}, lease, succeeded=False
                )
                return
            async with queue.native_publication(lease):
                await dispatcher.report(
                    work.request,
                    work.attempt.deadline,
                    "in_progress",
                    workflow_policy_revision=revision,
                    workflow_digest=workflow_digest,
                    members=work.members,
                    acceptance=work.acceptance,
                )
            return
        run_id = work.run_id
        newly_verified = work.attempt.state == "running"
        if newly_verified:
            evidence = ValidationEvidence(repo)
            try:
                run_id = await evidence.find_run(work.request, work.attempt.created_at, run_id)
                if run_id is None:
                    if await queue.retire_missing_native_run(work, lease):
                        await QueueJob(
                            queue_id=queue.id, routing_id=queue.bound_routing_id
                        ).retry_soon()
                    return
                run = await evidence.verified_run(
                    work.request, run_id, run_attempt=work.run_attempt
                )
                await queue.bind_validation_run(work.attempt.id, run_id, lease)
                result = await evidence.result(work.request, run, run_attempt=work.run_attempt)
                if result is None:
                    return
            except OutdatedWorkflowRun as exc:
                if await self._discard_outdated_dispatch(queue, repo, work, lease, dispatched=True):
                    return
                await queue.finish_native_validation(
                    work, {"error": str(exc)}, lease, succeeded=False
                )
                return
            except InvalidValidation as exc:
                await queue.finish_native_validation(
                    work,
                    {
                        "error": str(exc),
                        **(
                            {"rerunnable": True}
                            if isinstance(exc, FailedValidation)
                            and work.request.coverage_source_attempt_id is None
                            else {}
                        ),
                    },
                    lease,
                    succeeded=False,
                )
                return
            await queue.finish_native_validation(work, result, lease, succeeded=True)
        # Saved results are final; the gateway verifies evidence before any new success write.
        assert run_id is not None
        selection = NativeSelection.model_validate(work.batch.candidate)
        snapshot = await self._snapshot(repo, queue, proof_prefix=len(selection.entries))
        if snapshot.repository_id != self.repository_id:
            raise ValueError("Native queue repository identity changed")
        if await self._timeout(repo, policy) != timeout:
            raise ValueError("Native queue deadline changed during validation")
        await queue.renew(lease, timedelta(seconds=60))
        main_advance = await self._validation_advance_from(repo, snapshot, work.batch)
        if await queue.authorize_native_result(
            work,
            snapshot,
            lease,
            main_advance_from=main_advance,
            equivalent_candidates=await self._equivalent_candidates(
                repo, snapshot, work, main_advance
            ),
        ):
            candidate = selection.candidate(snapshot)
            assert candidate is not None
            acceptance = (
                CandidateAcceptance(base_sha=snapshot.main_sha, candidate_sha=candidate.head_sha)
                if candidate.head_sha != work.request.candidate_sha
                else None
            )
            async with queue.native_publication(lease, timeout_seconds=30):
                await dispatcher.report(
                    work.request,
                    work.attempt.deadline,
                    "success",
                    run_id=run_id,
                    workflow_policy_revision=revision,
                    workflow_digest=workflow_digest,
                    members=work.members,
                    acceptance=acceptance,
                    test_exception=work.test_exception,
                )

            if work.test_exception is not None:
                await queue.record_evidence(work.attempt.id, "test-exception-published", {}, lease)
        elif newly_verified and selection.candidate(snapshot) is None:
            await QueueJob(queue_id=queue.id, routing_id=queue.bound_routing_id).retry_soon()

    async def cancel_validation(
        self, queue: MergeQueue, work: NativeWork, run_id: int, lease: Lease
    ) -> None:
        config, dispatcher = self.config, self.dispatcher
        if config is None or dispatcher is None:
            raise PermissionError("Queue validation gateway is unavailable")
        async with self.open_repo(queue) as repo:
            snapshot = await repo.native_queue(queue.target_branch)
            if snapshot.repository_id != self.repository_id:
                raise PermissionError("Queue repository identity changed")
            candidate = NativeSelection.model_validate(work.batch.candidate).candidate(snapshot)
            if candidate is None:
                raise ValueError("Queue candidate is no longer current")
            if (candidate.head_sha, snapshot.main_sha) != (
                work.request.candidate_sha,
                work.batch.base_sha,
            ):
                advance = await self._validation_advance_from(repo, snapshot, work.batch)
                equivalent = await self._equivalent_candidates(repo, snapshot, work, advance)
                if not await work.replacement(
                    snapshot, main_advance_from=advance, equivalent_candidates=equivalent
                ):
                    raise ValueError("Queue candidate changed before cancellation")
        async with queue.native_publication(lease, timeout_seconds=30):
            if min(work.attempt.deadline, work.batch.deadline) <= datetime.now(UTC):
                raise ValueError("Validation attempt expired before cancellation")
            await dispatcher.report(
                work.request,
                work.attempt.deadline,
                "cancel_validation",
                run_id=run_id,
                workflow_policy_revision=config.workflow_policy_revision
                if config.sync_workflow_policy
                else None,
                workflow_digest=config.workflow_digest if config.sync_workflow_policy else None,
                members=work.members,
            )

    async def _discard_outdated_dispatch(
        self,
        queue: MergeQueue,
        repo: RepoClient,
        work: NativeWork,
        lease: Lease,
        *,
        dispatched: bool = False,
    ) -> bool:
        """Drop an attempt whose dispatch lost a race with main or a GitHub candidate rebuild.

        The gateway rejects a request whose main or candidate is no longer current before it
        records a receipt, so the attempt is forgotten. A request that passes that check can
        still start on a newer main (``dispatched``), which the run identity check rejects
        before binding it; that attempt keeps its receipt and checks, so it is retired instead.
        Either way nothing was tested, so the attempt should not spend the batch's budget.
        """
        try:
            snapshot = await self._snapshot(repo, queue)
        except TimeoutError:
            raise
        except Exception:
            logger.exception(
                "Queue could not reread GitHub after a rejected dispatch",
                extra={"attempt_id": str(work.attempt.id)},
            )
            return False
        discard = (
            queue.retire_outdated_run_attempt if dispatched else queue.discard_undispatched_attempt
        )
        if not work.outdated_by(snapshot) or not await discard(work, lease):
            return False
        logger.info(
            "Queue dispatch raced a GitHub candidate rebuild; validating the new candidate",
            extra={
                "attempt_id": str(work.attempt.id),
                "tested_main": work.request.workflow_sha,
                "current_main": snapshot.main_sha,
            },
        )
        return True

    async def _main_advance_from(
        self, repo: RepoClient, snapshot: NativeQueueSnapshot, batch: Batch
    ) -> str | None:
        if self.config is None or not self.config.allow_main_advance:
            return None
        observed = batch.policy.get("observed_main_sha", batch.base_sha)
        if not isinstance(observed, str):
            raise ValueError("Invalid observed main revision")
        for base in {batch.base_sha, observed}:
            if base != snapshot.main_sha and await repo.merge_base(base, snapshot.main_sha) != base:
                return None
        return batch.base_sha

    async def _validation_advance_from(
        self, repo: RepoClient, snapshot: NativeQueueSnapshot, batch: Batch
    ) -> str | None:
        base = await self._main_advance_from(repo, snapshot, batch)
        if base is None:
            return None
        assert self.config is not None
        if self.config.workflow_digest is None and base != snapshot.main_sha:
            if await repo.validation_source_digest(base) != await repo.validation_source_digest(
                snapshot.main_sha
            ):
                return None
        return base

    async def _equivalent_candidates(
        self,
        repo: RepoClient,
        snapshot: NativeQueueSnapshot,
        work: NativeWork | None,
        main_advance_from: str | None,
    ) -> tuple[str, str] | None:
        if work is None or main_advance_from in {None, snapshot.main_sha}:
            return None
        candidate = await work.shrunk_candidate(snapshot)
        if candidate is None:
            return None
        tested, replacement = work.request.candidate_sha, candidate.head_sha
        try:
            original_tree, replacement_tree = await asyncio.gather(
                repo.commit_tree_sha(tested), repo.commit_tree_sha(replacement)
            )
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            logger.info("Queue candidate tree unavailable for reuse", extra={"candidate": tested})
            return None
        return (tested, replacement) if original_tree == replacement_tree else None

    @staticmethod
    def _deferral_prefix(
        snapshot: NativeQueueSnapshot, cutoff: int
    ) -> dict[int, dict[str, object]]:
        assert snapshot.queue is not None
        return {
            entry.position: entry.model_dump(
                exclude={
                    "squash_proven": True,
                    "squash_disproven": True,
                    "pull": {"mergeable", "review_threads"},
                }
            )
            for entry in snapshot.queue.entries.nodes
            if entry.position <= cutoff
        }

    async def _recover(
        self,
        queue: MergeQueue,
        repo: RepoClient,
        snapshot: NativeQueueSnapshot,
        lease: Lease,
    ) -> bool:
        decision = await queue.pending_native_recovery(lease)
        if decision is None:
            return False
        try:
            history = await queue.history(decision.proposal.batch_id)
            main_advance = await self._main_advance_from(repo, snapshot, history.batch)
            if snapshot.main_sha != history.batch.base_sha and decision.status == "pending":
                # A compatible advance keeps the tested PRs and heads, so the removal stands;
                # any other advance needs replacement validation before attributing a culprit.
                selection = NativeSelection.model_validate(history.batch.candidate)
                saved = next(
                    (
                        evidence.reference.get("members")
                        for evidence in history.evidence
                        if evidence.attempt_id == decision.proposal.attempt_id
                        and evidence.key == "native-members"
                    ),
                    None,
                )
                built = selection.candidate(snapshot) is not None
                if (
                    history.batch.state != "active"
                    or history.batch.deadline <= datetime.now(UTC)
                    or (
                        built
                        and saved
                        != [
                            member.model_dump(mode="json")
                            for member in await selection.members(snapshot)
                        ]
                    )
                    or (not built and snapshot.queue is not None and selection.settled(snapshot))
                    or await self._validation_advance_from(repo, snapshot, history.batch) is None
                ):
                    await queue.settle_native_deferral(decision, snapshot, lease, supersede=True)
                    return False
                if not built or history.batch.policy.get("observed_main_sha") != snapshot.main_sha:
                    return False
            if decision.status == "applying":
                # A previous worker may have sent the mutation. Read the outcome; never resend it.
                await queue.settle_native_deferral(
                    decision, snapshot, lease, main_advance_from=main_advance
                )
                return True
            if self.dispatcher is None:
                raise ValueError("Native deferral transport is unavailable")
            if self.config is None or history.batch.policy.get("trust") != self.config.native_trust:
                raise ValueError("Recovery policy changed")
            if history.batch.state != "active" or history.batch.deadline <= datetime.now(UTC):
                raise ValueError("Recovery batch is inactive or expired")
            candidate = NativeSelection.model_validate(history.batch.candidate).candidate(snapshot)
            if candidate is None or (
                candidate.head_sha != decision.proposal.candidate_sha
                and snapshot.main_sha == history.batch.base_sha
            ):
                raise ValueError("Recovery candidate changed")
            policy = QueuePolicy.model_validate(history.batch.policy["policy"])
            if await self._timeout(repo, policy) != history.batch.policy.get("timeout_seconds"):
                raise ValueError("Native queue deadline changed")
            attempt = next(
                attempt
                for attempt in history.attempts
                if attempt.id == decision.proposal.attempt_id
            )
            references = {
                evidence.key: evidence.reference
                for evidence in history.evidence
                if evidence.attempt_id == attempt.id
            }
            workflow_policy = references.get("workflow-policy", {})
            envelope = DispatchEnvelope.model_validate(
                {
                    "contract": references["native-request"],
                    "expires_at": attempt.deadline,
                    "workflow_policy_revision": workflow_policy.get("revision"),
                    "workflow_digest": workflow_policy.get("digest"),
                    "members": references.get("native-members", {}).get("members", []),
                }
            )
            current = await self._snapshot(repo, queue)
            if (
                snapshot.queue is None
                or current.queue is None
                or current.queue.id != snapshot.queue.id
                or current.repository_id != snapshot.repository_id
                or current.repository != snapshot.repository
                or current.branch != snapshot.branch
            ):
                raise ValueError("Queue identity changed before deferral")
            if current.main_sha != snapshot.main_sha:
                logger.info(
                    "Main advanced during deferral checks", extra={"queue_id": str(queue.id)}
                )
                return True
            cutoff = snapshot.buildable[len(candidate.members) - 1].position
            if self._deferral_prefix(current, cutoff) != self._deferral_prefix(snapshot, cutoff):
                raise ValueError("Queue prefix changed before deferral; operator review required")
            await queue.renew(lease, timedelta(seconds=60))
            await queue.start_native_deferral(decision, current, lease)
            member = decision.proposal.member
            assert member is not None
            acceptance = (
                CandidateAcceptance(base_sha=current.main_sha, candidate_sha=candidate.head_sha)
                if candidate.head_sha != envelope.contract.candidate_sha
                else None
            )
            try:
                async with queue.native_publication(
                    lease,
                    timeout_seconds=30 if decision.proposal.additional_members else 5,
                ):
                    await self.dispatcher.defer(
                        envelope,
                        decision.proposal.request_key,
                        member,
                        additional_members=decision.proposal.additional_members,
                        expires_at=history.batch.deadline,
                        acceptance=acceptance,
                    )
            except (httpx2.HTTPError, TimeoutError) as exc:
                if isinstance(exc, httpx2.HTTPStatusError) and exc.response.status_code < 500:
                    raise
                logger.warning(
                    "Reconciling ambiguous dispatch gateway deferral response",
                    extra={"queue_id": str(queue.id)},
                    exc_info=True,
                )
            after = await repo.native_queue(queue.target_branch, prove_squashes=False)
            if after.repository_id != self.repository_id:
                raise ValueError("Native queue repository identity changed")
            await queue.settle_native_deferral(
                decision,
                after,
                lease,
                main_advance_from=await self._main_advance_from(repo, after, history.batch),
            )
        except LeaseLost, TimeoutError:
            raise
        except Exception as exc:
            logger.exception(
                "Native deferral requires operator review", extra={"queue_id": str(queue.id)}
            )
            # Save the ambiguity and stop new work. A timeout outside this block leaves the
            # applying intent for the next reconciliation, which also never repeats removal.
            await queue.settle_native_deferral(
                decision, snapshot, lease, error=f"{type(exc).__name__}: {exc}"
            )
        return True

    async def _reconcile_checks(
        self, queue: MergeQueue, repo: RepoClient, snapshot: NativeQueueSnapshot, lease: Lease
    ) -> None:
        """Move stale checks forward from this pass's snapshot; the update bounds the report."""
        assert self.dispatcher is not None
        async with asyncio.timeout(8):
            history = await queue.native_validation_history(lease)
            main_advance = (
                await self._validation_advance_from(repo, snapshot, history[0].batch)
                if history
                else None
            )
            equivalent = await self._equivalent_candidates(
                repo, snapshot, history[0] if history else None, main_advance
            )
        async with queue.native_check_update(
            snapshot,
            lease,
            main_advance_from=main_advance,
            equivalent_candidates=equivalent,
        ) as update:
            if update is None:
                return
            envelope = update.envelope
            if envelope.expires_at <= datetime.now(UTC) - timedelta(days=1):
                logger.warning(
                    "Native check cleanup exceeded receipt retention",
                    extra={"attempt_id": str(envelope.contract.attempt_id)},
                )
                return
            await self.dispatcher.report(
                envelope.contract,
                envelope.expires_at,
                update.state,
                workflow_policy_revision=envelope.workflow_policy_revision,
                workflow_digest=envelope.workflow_digest,
                members=envelope.members,
                acceptance=update.acceptance,
            )

    async def _schedule_conflict(
        self, queue: MergeQueue, snapshot: NativeQueueSnapshot, lease: Lease
    ) -> None:
        if snapshot.queue is None or queue.paused:
            return
        now = datetime.now(UTC)
        for entry in sorted(snapshot.queue.entries.nodes, key=lambda entry: entry.position):
            pull = entry.pull
            unmergeable = entry.state == "UNMERGEABLE"
            stale_head = entry.stale_head or entry.squash_disproven
            if pull.state != "OPEN" or (
                not unmergeable
                and not stale_head
                and (
                    # A stacked draft still blocks batch selection, so match it by its stack target.
                    (pull.target_branch if pull.draft else pull.branch) != queue.target_branch
                    or (pull.repository or "").lower() != snapshot.repository.lower()
                )
            ):
                continue
            if unmergeable:
                reason = "unmergeable"
            elif entry.stale_head:
                reason = "stale_head"
            elif stale_head:
                reason = "unproven_squash"
            elif pull.draft:
                reason = "draft"
            elif pull.mergeable == "CONFLICTING":
                reason = "conflict"
            elif pull.review_decision == "REVIEW_REQUIRED":
                reason = "review_required"
            elif pull.review_decision == "CHANGES_REQUESTED":
                reason = "changes_requested"
            elif pull.review_decision in {None, "APPROVED"} and (
                pull.review_threads is None or pull.review_threads.may_have_unresolved
            ):
                reason = "unresolved_threads"
            else:
                continue
            # GitHub can mark a just-queued stack PR unmergeable before it builds, and removing
            # one ejects the PRs stacked above it, so its removal waits out the build grace.
            due = (
                max(now, entry.enqueued_at + NATIVE_BUILD_GRACE)
                if reason == "unmergeable" and pull.stack_number is not None
                else now
                if reason in {"conflict", "unmergeable"}
                else now + timedelta(minutes=1)
            )
            request = ConflictRemoval(
                repository_id=snapshot.repository_id,
                entry_id=entry.id,
                number=pull.number,
                head_sha=pull.head_sha,
                main_sha=snapshot.main_sha,
                enqueued_at=entry.enqueued_at,
                expires_at=now + timedelta(minutes=5),
                reason=reason,
                candidate_sha=entry.head_sha if reason == "unproven_squash" else None,
            )
            _, predecessors = self._conflict_context(snapshot, request)
            key = (
                f"merge-queue-{reason}:{queue.id}:{entry.id}:{pull.head_sha}:{entry.head_sha}"
                if reason == "unproven_squash"
                else f"merge-queue-{reason}:{queue.id}:{entry.id}:{pull.head_sha}"
                if reason == "stale_head"
                else f"merge-queue-{reason}:{queue.id}:{entry.id}:{pull.head_sha}:{snapshot.main_sha}"
            )
            async with queue.native_publication(lease):
                await jobs.schedule(
                    JOB_KIND,
                    QueueJob(
                        queue_id=queue.id,
                        routing_id=queue.bound_routing_id,
                        conflict=request,
                        enqueue_event_id=pull.enqueue_event_id,
                        queue_predecessors=predecessors,
                    ).model_dump(mode="json"),
                    due_at=due,
                    key=key,
                    replace=False,
                )

    async def reconcile(self, payload: QueueJob) -> None:
        if payload.queue_id != self.queue_id:
            return
        queue = await MergeQueue.load(payload.queue_id, payload.routing_id)
        if queue is None or queue.mode != "native":
            return
        async with self.open_repo(queue) as repo:
            await self._reconcile(queue, repo, payload)

    async def _warm_squash_proofs(
        self, repo: RepoClient, queue: MergeQueue, *, proof_prefix: int | None
    ) -> None:
        """Fill the immutable proof cache before the bounded reconciliation read."""
        try:
            async with asyncio.timeout(_SQUASH_WARMUP_SECONDS):
                await repo.native_queue(queue.target_branch, proof_prefix=proof_prefix)
        except Exception:
            logger.warning(
                "Native squash proof warm-up deferred",
                extra={"queue_id": str(queue.id)},
                exc_info=True,
            )

    @staticmethod
    def _conflict_context(
        snapshot: NativeQueueSnapshot, request: ConflictRemoval
    ) -> tuple[ConflictSource | None, tuple[int, ...]]:
        if request.reason not in {"conflict", "unmergeable"} or snapshot.queue is None:
            return None, ()
        entries = snapshot.queue.entries.nodes
        for entry in entries:
            pull = entry.pull
            if (
                entry.id != request.entry_id
                or pull.number != request.number
                or pull.head_sha != request.head_sha
                or pull.state != "OPEN"
                or pull.branch != snapshot.branch
                or snapshot.branch != "main"
                or pull.base_ref_sha != snapshot.main_sha
            ):
                continue
            if pull.mergeable == "CONFLICTING":
                return "main", ()
            earlier = tuple(prior for prior in entries if prior.position < entry.position)
            if (
                entry.state == "UNMERGEABLE"
                and pull.mergeable == "MERGEABLE"
                and any(prior.head_sha and prior.state != "UNMERGEABLE" for prior in earlier)
            ):
                return "queue", tuple(prior.pull.number for prior in earlier)
        return None, ()

    async def _reconcile(self, queue: MergeQueue, repo: RepoClient, payload: QueueJob) -> None:
        warmup = payload.conflict is None
        ttl = timedelta(seconds=_SQUASH_WARMUP_SECONDS + 15) if warmup else _RECONCILE_LEASE
        lease = await queue.claim(uuid7(), ttl, config=self.config)
        # Reconcile passes hold the lease almost continuously, so a removal waits for a gap
        # instead of spending its few backoff attempts before it expires.
        while (
            lease is None
            and payload.conflict is not None
            and datetime.now(UTC) < payload.conflict.expires_at
        ):
            await asyncio.sleep(_LEASE_POLL_SECONDS)
            lease = await queue.claim(uuid7(), ttl, config=self.config)
        if lease is None:
            if payload.conflict is not None or payload.retry_on_busy:
                raise LeaseLost("Queue work is waiting for the queue lease")
            return
        result: ConflictRemovalResult | None = None
        conflict_source: ConflictSource | None = None
        predecessors: tuple[int, ...] = ()
        recovery = None
        try:
            if warmup:
                fast_prefix = (
                    self.config.policy.max_batch_size
                    if payload.retry_on_busy and self.config is not None
                    else None
                )
                await self._warm_squash_proofs(repo, queue, proof_prefix=fast_prefix)
                await queue.renew(
                    lease, _RECONCILE_LEASE, check_configuration=self.config is not None
                )
            async with asyncio.timeout(45):
                current = await MergeQueue.load(queue.id, queue.bound_routing_id)
                if current is None or current.mode != "native":
                    return
                queue = current
                if self.dispatcher is not None and payload.conflict is not None:
                    if payload.conflict.reason != "operator":
                        snapshot = await repo.native_queue(
                            queue.target_branch, prove_squashes=False
                        )
                        if snapshot.repository_id != self.repository_id:
                            raise ValueError("Native queue repository identity changed")
                        conflict_source, predecessors = self._conflict_context(
                            snapshot, payload.conflict
                        )
                        if payload.queue_predecessors and (
                            snapshot.queue is None
                            or not any(
                                entry.id == payload.conflict.entry_id
                                for entry in snapshot.queue.entries.nodes
                            )
                        ):
                            conflict_source, predecessors = "queue", payload.queue_predecessors
                    request = payload.conflict.model_copy(
                        update={
                            "receipt_only": queue.paused
                            or payload.conflict.expires_at <= datetime.now(UTC)
                        }
                    )
                    if request.reason == "operator" and not request.receipt_only:
                        decision = await queue.pending_native_recovery(lease)
                        if (
                            decision is not None
                            and decision.status == "applying"
                            and any(member.number == request.number for member in decision.members)
                        ):
                            raise LeaseLost("Watchdog removal is waiting for deferral settlement")
                    async with (
                        nullcontext()
                        if request.receipt_only
                        else queue.native_publication(lease, timeout_seconds=30)
                    ):
                        result = await self.dispatcher.remove_conflict(request)
                    return
                snapshot = await self._snapshot(repo, queue)
                if snapshot.repository_id != self.repository_id:
                    raise ValueError("Native queue repository identity changed")
                await queue.record_native_snapshot(snapshot, lease)
                if self.dispatcher is not None:
                    try:
                        await self._schedule_conflict(queue, snapshot, lease)
                        if not await self._recover(queue, repo, snapshot, lease):
                            await self._validate(queue, repo, snapshot, lease)
                    finally:
                        try:
                            await self._reconcile_checks(queue, repo, snapshot, lease)
                        except LeaseLost:
                            logger.info(
                                "Native check cleanup lost its lease",
                                extra={"queue_id": str(queue.id)},
                            )
                        except Exception:
                            logger.exception(
                                "Native check reconciliation failed",
                                extra={"queue_id": str(queue.id)},
                            )
        finally:
            if self.config is not None and self.config.recovery is not None:
                from openswe.merge_queue.diagnosis import QueueRecovery

                try:
                    async with asyncio.timeout(8):
                        current = await MergeQueue.load(queue.id, queue.bound_routing_id)
                        if current is not None:
                            recovery = QueueRecovery(self.config, current)
                            await recovery.reconcile(lease)
                except Exception:
                    logger.exception(
                        "Queue recovery delivery deferred", extra={"queue_id": str(queue.id)}
                    )
            try:
                async with asyncio.timeout(10):
                    await queue.prune_history(
                        datetime.now(UTC)
                        - timedelta(days=self.config.retention_days if self.config else 90),
                        lease,
                    )
            except LeaseLost:
                logger.info(
                    "Native queue cleanup lost its lease", extra={"queue_id": str(queue.id)}
                )
            except Exception:
                logger.exception(
                    "Native queue history cleanup failed", extra={"queue_id": str(queue.id)}
                )
            try:
                async with asyncio.timeout(10):
                    await queue.release(lease)
            except LeaseLost:
                logger.info("Native queue lease no longer held", extra={"queue_id": str(queue.id)})

            if (
                payload.conflict is not None
                and result is not None
                and (result.removed is not None or result.uncertain or result.forbidden)
                and recovery is not None
            ):
                async with asyncio.timeout(90):
                    await recovery.notify_conflict(
                        payload.conflict,
                        result,
                        enqueue_event_id=payload.enqueue_event_id,
                        conflict_source=conflict_source,
                        queue_predecessors=predecessors,
                    )
