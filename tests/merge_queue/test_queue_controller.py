"""Trusted workflow and repository identity are checked before controller operations."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid7

import httpx2
import pytest

from openswe.github import http as github_http
from openswe.github.http import GitHubClient, RepoClient
from openswe.github.merge_file import blob_oid, merge_file
from openswe.github.metering import MeteredTransport
from openswe.github.queue import NativeQueueSnapshot
from openswe.github.repositories import Repository
from openswe.merge_queue.admission import CheckSource, QueuePolicy
from openswe.merge_queue.configuration import QueueConfiguration
from openswe.merge_queue.controller import QueueController
from openswe.merge_queue.diagnosis import QueueRecovery
from openswe.merge_queue.dispatch import ConflictRemoval, ConflictRemovalResult, DispatchEnvelope
from openswe.merge_queue.native import NativeQueueRuntime
from openswe.merge_queue.recovery import RecoveryDecision, RecoveryMember, RecoveryProposal
from openswe.merge_queue.runtime import QueueJob
from openswe.merge_queue.store import LeaseLost, MergeQueue, NativeSelection
from openswe.merge_queue.validation_contract import ValidationPolicy, ValidationRequest


def native_response(
    numbers: tuple[int, ...] = (1, 2, 3), main: str = "a" * 40
) -> dict[str, object]:
    entries = []
    base = main
    for position, number in enumerate(numbers, 1):
        head = f"{number:040x}"
        candidate = hashlib.sha1(f"{base}:{head}".encode()).hexdigest()
        entries.append(
            {
                "id": f"entry-{number}",
                "position": position,
                "state": "AWAITING_CHECKS",
                "enqueuedAt": "2026-01-01T00:00:00Z",
                "baseCommit": {"oid": base},
                "headCommit": {
                    "oid": candidate,
                    "parents": {
                        "totalCount": 2,
                        "nodes": [{"oid": base}, {"oid": head}],
                    },
                },
                "pullRequest": {
                    "number": number,
                    "headRefOid": head,
                    "state": "OPEN",
                    "reviewDecision": "APPROVED",
                    "reviewThreads": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False},
                    },
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRepository": {"nameWithOwner": "acme/widgets"},
                },
            }
        )
        base = candidate
    return {
        "databaseId": 42,
        "nameWithOwner": "acme/widgets",
        "ref": {"name": "main", "target": {"oid": main}},
        "mergeQueue": {
            "id": "queue-1",
            "entries": {
                "totalCount": len(entries),
                "nodes": entries,
                "pageInfo": {"hasNextPage": False},
            },
        },
    }


@pytest.mark.parametrize("prefix", [None, 1])
async def test_native_squash_proves_head_without_waiting_for_tail(monkeypatch, prefix):
    response = squash_response()
    entries = response["mergeQueue"]["entries"]["nodes"]
    tail = entries[1]["headCommit"]["oid"]
    attempted = set()

    async def squash_includes(self, sha, *_args, **_kwargs):
        attempted.add(sha)
        if sha == tail:
            await asyncio.Future()
        return True

    monkeypatch.setattr(RepoClient, "squash_includes", squash_includes)
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, json={"data": {"repository": response}})
        )
    ) as http:
        snapshot = (
            await GitHubClient(http)
            .repo("acme", "widgets")
            .native_queue(
                "main", squash_timeout=0.1 if prefix is None else None, proof_prefix=prefix
            )
        )
    assert [[p.number for p in c.members] for c in snapshot.candidates.values()] == [[1]]
    assert len(snapshot.buildable) == 2
    assert not any(entry.squash_disproven for entry in snapshot.buildable)
    assert (tail in attempted) is (prefix is None)


async def test_squash_proofs_keep_their_slot_past_the_snapshot_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(github_http, "_PAGE_CONCURRENCY", 1)
    release = asyncio.Event()
    attempts: list[str] = []

    async def squash_includes(self, sha, *_args, **_kwargs):
        attempts.append(sha)
        await release.wait()
        return True

    monkeypatch.setattr(RepoClient, "squash_includes", squash_includes)

    async def snapshot(main: str) -> NativeQueueSnapshot:
        transport = httpx2.MockTransport(
            lambda _: httpx2.Response(
                200, json={"data": {"repository": squash_response((1,), main)}}
            )
        )
        async with httpx2.AsyncClient(transport=transport) as http:
            return (
                await GitHubClient(http)
                .repo("acme", "widgets")
                .native_queue("main", squash_timeout=0.1)
            )

    for main in ("a", "a", "b"):
        assert not (await snapshot(main * 40)).candidates
        assert len(attempts) == 1
    release.set()
    assert (await snapshot("b" * 40)).candidates
    assert len(attempts) == 2


@pytest.mark.parametrize("state", ["ready", "busy", "paused", "expired", "applying", "unrelated"])
async def test_native_operator_removal_forwards_without_inspecting_candidate(monkeypatch, state):
    queue = MagicMock(
        spec=MergeQueue,
        id=uuid7(),
        bound_routing_id=uuid7(),
        paused=state == "paused",
        mode="native",
    )
    monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=queue))
    if state == "busy":
        monkeypatch.setattr("openswe.merge_queue.native._LEASE_POLL_SECONDS", 0)
        queue.claim.side_effect = [None, None, Mock()]
    repo = Mock(spec=RepoClient)
    dispatch = Mock(remove_conflict=AsyncMock(return_value=None))
    worker = NativeQueueRuntime(queue.id, 42, Mock(), dispatcher=dispatch)
    now = datetime.now(UTC)
    request = ConflictRemoval(
        reason="operator",
        evidence="Candidate construction is stalled on this entry.",
        repository_id=42,
        entry_id="entry-42",
        number=42,
        head_sha="a" * 40,
        enqueued_at=now,
        expires_at=now + timedelta(minutes=-1 if state == "expired" else 5),
    )

    queue.pending_native_recovery.return_value = (
        Mock(status="applying", members=[Mock(number=42 if state == "applying" else 43)])
        if state in {"applying", "unrelated"}
        else None
    )
    payload = QueueJob(queue_id=queue.id, routing_id=queue.bound_routing_id, conflict=request)
    if state == "applying":
        with pytest.raises(LeaseLost, match="waiting for deferral settlement"):
            await worker._reconcile(queue, repo, payload)
        dispatch.remove_conflict.assert_not_awaited()
        queue.pending_native_recovery.return_value = None

    await worker._reconcile(queue, repo, payload)

    receipt_only = state in {"paused", "expired"}
    dispatch.remove_conflict.assert_awaited_once_with(
        request.model_copy(update={"receipt_only": receipt_only})
    )
    assert queue.native_publication.called is not receipt_only
    repo.native_queue.assert_not_called()


@pytest.mark.parametrize("stacked", [False, True])
async def test_native_draft_entry_is_scheduled_for_removal(monkeypatch, stacked):
    from openswe.jobs import queue as jobs

    response = native_response((1, 2))
    pull = response["mergeQueue"]["entries"]["nodes"][0]["pullRequest"]
    pull["isDraft"] = True
    if stacked:
        pull.update(baseRefName="lower-pr", stack={"baseRefName": "main"})
    queue = MagicMock(
        spec=MergeQueue, id=uuid7(), bound_routing_id=uuid7(), paused=False, target_branch="main"
    )
    schedule = AsyncMock()
    monkeypatch.setattr(jobs, "schedule", schedule)
    worker = NativeQueueRuntime(queue.id, 42, Mock())

    await worker._schedule_conflict(queue, NativeQueueSnapshot.model_validate(response), Mock())

    requests = [QueueJob.model_validate(call.args[1]).conflict for call in schedule.await_args_list]
    assert [(request.number, request.reason) for request in requests] == [(1, "draft")]


@pytest.mark.parametrize(
    "numbers,mergeable,main,base,expected",
    [
        ((2,), "CONFLICTING", "b", "b", "main"),
        ((1, 2), "MERGEABLE", "a", "a", "queue"),
        ((2,), "MERGEABLE", "a", "a", None),
        ((1, 2), "UNKNOWN", "a", "a", None),
        ((1, 2), "MERGEABLE", "b", "a", None),
        ((), "UNKNOWN", "b", "b", "queue"),
    ],
)
async def test_native_unmergeable_notice_uses_dequeue_snapshot(
    monkeypatch, numbers, mergeable, main, base, expected
):
    response = native_response(numbers, main=main * 40)
    if numbers:
        entry = response["mergeQueue"]["entries"]["nodes"][-1]
        entry.update(state="UNMERGEABLE", headCommit=None)
        entry["pullRequest"].update(mergeable=mergeable, baseRefOid=base * 40)
    queue = MagicMock(
        spec=MergeQueue,
        id=uuid7(),
        bound_routing_id=uuid7(),
        paused=False,
        target_branch="main",
        mode="native",
    )
    monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=queue))
    monkeypatch.setattr(QueueRecovery, "reconcile", AsyncMock())
    notify = AsyncMock()
    monkeypatch.setattr(QueueRecovery, "notify_conflict", notify)
    repo = Mock(spec=RepoClient)
    repo.native_queue.return_value = NativeQueueSnapshot.model_validate(response)
    member = RecoveryMember(entry_id="entry-2", number=2, head_sha=f"{2:040x}")
    result = ConflictRemovalResult(removed=member)
    dispatch = Mock(remove_conflict=AsyncMock(return_value=result))
    worker = NativeQueueRuntime(queue.id, 42, Mock(), config=Mock(), dispatcher=dispatch)
    now = datetime.now(UTC)
    request = ConflictRemoval(
        **member.model_dump(),
        reason="unmergeable",
        repository_id=42,
        main_sha="a" * 40,
        enqueued_at=now,
        expires_at=now + timedelta(minutes=5),
    )
    payload = QueueJob(
        queue_id=queue.id,
        routing_id=queue.bound_routing_id,
        conflict=request,
        queue_predecessors=(3,),
    )

    await worker._reconcile(queue, repo, payload)

    notify.assert_awaited_once_with(
        request,
        result,
        enqueue_event_id=None,
        conflict_source=expected,
        queue_predecessors=((1,) if numbers else (3,)) if expected == "queue" else (),
    )


@pytest.mark.parametrize("unresolved,more", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("head", ["main", "stack", "fork"])
@pytest.mark.parametrize("blocked", ["unmergeable", "stale_head", "unproven_squash"])
async def test_native_review_probes_do_not_block_later_entries(
    monkeypatch, unresolved, more, head, blocked
):
    from openswe.jobs import queue as jobs

    response = native_response((1, 2, 3))
    entries = response["mergeQueue"]["entries"]["nodes"]
    entries[0]["pullRequest"]["reviewThreads"] = {
        "nodes": [{"isResolved": not unresolved}],
        "pageInfo": {"hasNextPage": more},
    }
    if blocked == "unmergeable":
        entries[1].update(state="UNMERGEABLE", headCommit=None)
        entries[-1]["baseCommit"] = {"oid": entries[0]["headCommit"]["oid"]}
        entries[-1]["headCommit"]["parents"]["nodes"][0] = {"oid": entries[0]["headCommit"]["oid"]}
    elif blocked == "stale_head":
        entries[1]["headCommit"]["parents"]["nodes"][1] = {"oid": "9" * 40}
    else:
        entries[1]["headCommit"]["parents"] = {
            "totalCount": 1,
            "nodes": [{"oid": entries[0]["headCommit"]["oid"]}],
        }
        entries[1]["squash_disproven"] = True
    entries[1]["pullRequest"]["mergeable"] = "UNKNOWN"
    if head == "stack":
        entries[1]["pullRequest"].update(
            baseRefName="lower-pr", stack={"number": 99, "baseRefName": "main"}
        )
        entries[1]["enqueuedAt"] = datetime.now(UTC).isoformat()
    elif head == "fork":
        entries[1]["pullRequest"]["headRepository"] = {"nameWithOwner": "contributor/widgets"}
    entries[-1]["pullRequest"]["mergeable"] = "CONFLICTING"
    queue = MagicMock(
        spec=MergeQueue, id=uuid7(), bound_routing_id=uuid7(), paused=False, target_branch="main"
    )
    schedule = AsyncMock()
    monkeypatch.setattr(jobs, "schedule", schedule)
    worker = NativeQueueRuntime(queue.id, 42, Mock())

    await worker._schedule_conflict(queue, NativeQueueSnapshot.model_validate(response), Mock())

    requests = [QueueJob.model_validate(call.args[1]).conflict for call in schedule.await_args_list]
    assert [(request.number, request.reason) for request in requests] == (
        [(1, "unresolved_threads")] if unresolved or more else []
    ) + [(2, blocked), (3, "conflict")]
    for call, request in zip(schedule.await_args_list, requests, strict=True):
        if request.reason == "unmergeable" and head == "stack":
            assert request.enqueued_at + timedelta(minutes=3) == call.kwargs["due_at"]
            assert call.kwargs["due_at"] < request.expires_at
        elif request.reason == "unmergeable":
            assert call.kwargs["due_at"] <= datetime.now(UTC) < request.expires_at
        elif request.reason == "stale_head":
            assert datetime.now(UTC) < call.kwargs["due_at"] < request.expires_at
            assert call.kwargs["key"] == (
                f"merge-queue-stale_head:{queue.id}:{request.entry_id}:{request.head_sha}"
            )
        elif request.reason == "unproven_squash":
            candidate = entries[1]["headCommit"]["oid"]
            assert request.candidate_sha == candidate
            assert datetime.now(UTC) < call.kwargs["due_at"] < request.expires_at
            assert call.kwargs["key"] == (
                f"merge-queue-unproven_squash:{queue.id}:{request.entry_id}:"
                f"{request.head_sha}:{candidate}"
            )
        else:
            assert request.candidate_sha is None


@pytest.mark.parametrize("stacked", [False, True])
async def test_native_candidates_follow_commit_ancestry_through_recovery(stacked: bool) -> None:
    response = native_response()
    if stacked:
        for number, entry in enumerate(response["mergeQueue"]["entries"]["nodes"], 1):
            entry["pullRequest"]["stack"] = {"baseRefName": "main"}
            if number > 1:
                entry["pullRequest"]["baseRefName"] = f"pr-{number - 1}"

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        assert json.loads(request.content)["variables"]["ref"] == "refs/heads/main"
        return httpx2.Response(200, json={"data": {"repository": response}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        initial = await repo.native_queue("main")
        assert [[p.number for p in c.members] for c in initial.candidates.values()] == [
            [1],
            [1, 2],
            [1, 2, 3],
        ]
        assert initial.queue is not None
        # Dequeue B while GitHub still exposes C's old ABC commit.
        stale = initial.model_copy(
            update={
                "queue": initial.queue.model_copy(
                    update={
                        "entries": initial.queue.entries.model_copy(
                            update={
                                "nodes": (
                                    initial.queue.entries.nodes[0],
                                    initial.queue.entries.nodes[2],
                                ),
                                "total_count": 2,
                            }
                        ),
                    }
                )
            }
        )
        assert len(stale.candidates) == 1
        response = native_response((1, 3, 4))
        rebuilt = await repo.native_queue("main")
        assert [[p.number for p in c.members] for c in rebuilt.candidates.values()] == [
            [1],
            [1, 3],
            [1, 3, 4],
        ]
        ac, acd = list(rebuilt.candidates)[1:]
        # D's candidate is unchanged when AC lands; membership is now relative to new main.
        response = native_response((4,), main=ac)
        after_merge = await repo.native_queue("main")
        assert list(after_merge.candidates) == [acd]
        assert [p.number for p in after_merge.candidates[acd].members] == [4]
        assert after_merge.candidates[acd].base_sha == ac


@pytest.mark.parametrize(
    "fault", ["changed_head", "unbuilt_prefix", "overflow", "graphql_error", "stack_target"]
)
async def test_native_observation_never_infers_members_from_incomplete_state(fault: str) -> None:
    snapshot = NativeQueueSnapshot.model_validate(native_response())
    assert snapshot.queue is not None
    first, *rest = snapshot.queue.entries.nodes
    if fault == "changed_head":
        first = first.model_copy(
            update={"pull": first.pull.model_copy(update={"head_sha": "f" * 40})}
        )
    elif fault == "unbuilt_prefix":
        first = first.model_copy(update={"head_sha": None, "base_sha": None, "parents": ()})
    elif fault == "stack_target":
        first = first.model_copy(
            update={"pull": first.pull.model_copy(update={"stack_base": "release"})}
        )
    entries = snapshot.queue.entries.model_copy(
        update={"nodes": (first, *rest), "has_next": fault == "overflow"}
    )
    snapshot = snapshot.model_copy(
        update={"queue": snapshot.queue.model_copy(update={"entries": entries})}
    )

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, object] = {"data": {"repository": snapshot.model_dump(mode="json")}}
        if fault == "graphql_error":
            body["errors"] = [{"message": "Access denied"}]
        return httpx2.Response(200, json=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        if fault in {"overflow", "graphql_error"}:
            with pytest.raises(ValueError):
                await repo.native_queue("main")
        else:
            assert (await repo.native_queue("main")).candidates == {}


@pytest.mark.parametrize(
    ("mode", "fault"),
    [
        ("custom", None),
        ("custom", "repository"),
        ("custom", "workflow"),
        ("native", None),
        ("native", "repository"),
    ],
)
async def test_controller_rejects_changed_trusted_inputs(
    monkeypatch: pytest.MonkeyPatch, mode: Literal["custom", "native"], fault: str | None
) -> None:
    monkeypatch.setenv("GITHUB_APP_ID", "99")
    if mode == "custom":
        monkeypatch.setenv("MERGE_QUEUE_DISPATCH_SECRET", "s" * 32)
    else:
        monkeypatch.delenv("MERGE_QUEUE_DISPATCH_SECRET", raising=False)
    repository = Repository(full_name="acme/widgets")
    queue = MergeQueue(
        routing_id=uuid7(), repository_id=repository.id, target_branch="main", mode=mode
    )
    workflow = b"reviewed workflow"
    controller = QueueController(
        QueueConfiguration(
            mode=mode,
            routing_id=queue.bound_routing_id,
            repository="acme/widgets",
            repository_id=42,
            dispatch_url="https://dispatcher.example/queue" if mode == "custom" else None,
            operator_emails=frozenset({"operator@example.com"}),
            workflow_digest=hashlib.sha256(workflow).hexdigest() if mode == "custom" else None,
            policy=QueuePolicy(
                checks={"checks": CheckSource(app_id=1, workflow_path=".github/workflows/ci.yml")},
                validation=ValidationPolicy(dispatch_actor_id=789),
            )
            if mode == "custom"
            else QueuePolicy(checks={}),
        )
    )
    monkeypatch.setattr(Repository, "get", AsyncMock(return_value=repository))

    def respond(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/repos/acme/widgets":
            return httpx2.Response(200, json={"id": 43 if fault == "repository" else 42})
        if mode == "custom" and path.endswith("/branches/main"):
            return httpx2.Response(200, json={"commit": {"sha": "a" * 40}})
        if mode == "custom" and path.endswith(
            "/contents/.github/workflows/merge_queue_validate.yml"
        ):
            assert request.url.params["ref"] == "a" * 40
            return httpx2.Response(200, content=b"changed" if fault == "workflow" else workflow)
        pytest.fail(f"Unexpected GitHub request: {path}")

    @asynccontextmanager
    async def as_app(
        owner: str, repo: str, *, permissions: dict[str, str]
    ) -> AsyncIterator[GitHubClient]:
        assert (owner, repo) == ("acme", "widgets")
        if mode == "native":
            assert permissions == {"contents": "read", "metadata": "read", "pull_requests": "read"}
        else:
            assert permissions["actions"] == "read"
            assert permissions["contents"] == "write"
            assert "variables" not in permissions
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
            yield GitHubClient(http)

    monkeypatch.setattr(GitHubClient, "as_app", as_app)
    if fault:
        with pytest.raises(ValueError):
            async with controller.open_repo(queue):
                pytest.fail("Untrusted inputs reached the controller")
    else:
        async with controller.open_repo(queue) as repo:
            assert isinstance(repo, RepoClient) and repo.full_name == "acme/widgets"


async def test_deferral_leaves_stacked_tail_for_validation():
    response = native_response((1, 2))
    response["mergeQueue"]["entries"]["nodes"][1]["pullRequest"].update(
        baseRefName="pr-1", stack={"baseRefName": "main"}
    )
    snapshot = NativeQueueSnapshot.model_validate(response)
    after = NativeQueueSnapshot.model_validate(native_response((2,)))
    candidate = next(iter(snapshot.candidates.values()))
    member = RecoveryMember(entry_id="entry-1", number=1, head_sha=f"{1:040x}")
    contract = ValidationRequest(
        repository="acme/widgets",
        batch_id=uuid7(),
        attempt_id=uuid7(),
        candidate_sha=candidate.head_sha,
        workflow_sha=snapshot.main_sha,
        dispatch_actor_id=123,
    )
    proposal = RecoveryProposal(
        request_key=uuid7(),
        batch_id=contract.batch_id,
        attempt_id=contract.attempt_id,
        candidate_sha=contract.candidate_sha,
        action="defer",
        member=member,
        reason="PR introduces the regression",
    )
    decision = RecoveryDecision(
        proposal=proposal, members=(member,), thread_id="thread", generation=None, status="pending"
    )
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    queue = MagicMock(spec=MergeQueue, target_branch="main")
    queue.pending_native_recovery.return_value = decision
    queue.history.return_value = Mock(
        batch=Mock(
            base_sha=snapshot.main_sha,
            state="active",
            deadline=deadline,
            policy={"trust": "trust", "policy": {"checks": {}}, "timeout_seconds": 30},
            candidate=NativeSelection(entries=(snapshot.buildable[0],)).model_dump(),
        ),
        attempts=[Mock(id=contract.attempt_id, deadline=deadline)],
        evidence=[
            Mock(
                attempt_id=contract.attempt_id,
                key="native-request",
                reference=contract.model_dump(),
            )
        ],
    )
    repo = Mock(spec=RepoClient)
    repo.native_queue.side_effect = [snapshot, after]
    repo.merge_base.return_value = member.head_sha
    dispatch = Mock(defer=AsyncMock())
    worker = NativeQueueRuntime(
        uuid7(),
        42,
        Mock(),
        config=Mock(native_trust="trust", allow_main_advance=False),
        dispatcher=dispatch,
    )
    worker._timeout = AsyncMock(return_value=30)
    lease = Mock()

    assert await worker._recover(queue, repo, snapshot, lease)

    repo.merge_base.assert_not_awaited()
    dispatch.defer.assert_awaited_once_with(
        DispatchEnvelope(contract=contract, expires_at=deadline),
        proposal.request_key,
        member,
        additional_members=(),
        expires_at=deadline,
        acceptance=None,
    )
    queue.settle_native_deferral.assert_awaited_once_with(
        decision, after, lease, main_advance_from=None
    )


def squash_response(numbers: tuple[int, ...] = (1, 2), main: str = "a" * 40) -> dict[str, object]:
    response = native_response(numbers, main)
    for entry in response["mergeQueue"]["entries"]["nodes"]:
        parents = entry["headCommit"]["parents"]
        parents.update(totalCount=1, nodes=parents["nodes"][:1])
    return response


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "head_blob",
        "mode",
        "submodule",
        "merged",
        "dropped_main",
        "conflict",
        "extra_file",
        "second",
    ],
)
async def test_native_squash_candidates_need_a_content_proof(fault: str | None) -> None:

    response = squash_response()
    entries = response["mergeQueue"]["entries"]["nodes"]
    squashes = [entry["headCommit"]["oid"] for entry in entries]
    heads = [entry["pullRequest"]["headRefOid"] for entry in entries]

    lines = [f"line {i}\n".encode() for i in range(8)]
    contents = {
        "base": b"".join(lines),
        "main": b"".join([b"main\n", *lines[1:]]),
        "head": b"".join([*lines[:7], b"head\n"]),
        "merged": b"".join([b"main\n", *lines[1:7], b"head\n"]),
        "clash": b"".join([b"clash\n", *lines[1:]]),
    }
    blobs = {blob_oid(data): data for data in contents.values()}

    def content(revision: str, applied: bool) -> str:
        if revision == "b" * 40:
            return "base"
        if not applied:
            return "main"
        if revision in heads:
            return "clash" if fault == "conflict" else "head"
        return {"merged": "merged", "dropped_main": "head", "conflict": "clash"}[fault]

    def files(number: int) -> list[dict[str, str]]:
        return [
            {"filename": f"pr{number}.py"},
            {"filename": f"pr{number}-new.py", "previous_filename": f"pr{number}-gone.py"},
        ]

    def entry(revision: str, path: str) -> dict[str, object] | None:
        number = int(path[2])
        mode = 33188
        if revision in squashes:
            applied = squashes.index(revision) + 1 >= number
            if applied and (fault == "head_blob" or (fault == "second" and number == 2)):
                return {"name": path, "oid": "0" * 40, "mode": mode}
            if applied and fault == "mode" and path == "pr1.py":
                mode = 33261
        else:
            applied = revision in heads and heads.index(revision) + 1 == number
        if fault == "submodule" and path == "pr1.py" and applied:
            pointer = "stale" if revision in squashes else "approved"
            return {"name": path, "oid": pointer, "mode": 57344}
        if path.endswith("-gone.py"):
            return None if applied else {"name": path, "oid": "gone", "mode": mode}
        if path.endswith("-new.py"):
            return {"name": path, "oid": "new", "mode": mode} if applied else None
        if fault in {"merged", "dropped_main", "conflict"} and path == f"pr{number}.py":
            return {
                "name": path,
                "oid": blob_oid(contents[content(revision, applied)]),
                "mode": mode,
            }
        return {"name": path, "oid": "new" if applied else "base", "mode": mode}

    def tree(expression: str) -> dict[str, object]:
        revision, directory = expression.split(":", 1)
        assert directory == ""
        names = [f"pr{n}{suffix}.py" for n in (1, 2) for suffix in ("", "-new", "-gone")]
        listed = [e for name in names if (e := entry(revision, name)) is not None]
        if fault == "extra_file" and revision in squashes:
            listed.append({"name": "pr9.py", "oid": "extra", "mode": 33188})
        return {"__typename": "Tree", "entries": listed}

    callers: set[str] = set()

    def respond(request: httpx2.Request) -> httpx2.Response:
        callers.add(MeteredTransport.caller())
        if "/git/blobs/" in request.url.path:
            return httpx2.Response(200, content=blobs[request.url.path.rsplit("/", 1)[1]])
        if request.url.path == "/graphql":
            payload = json.loads(request.content)
            if "mergeQueue" in payload["query"]:
                return httpx2.Response(200, json={"data": {"repository": response}})
            return httpx2.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            f"t{name[1:]}": tree(value)
                            for name, value in payload["variables"].items()
                            if name.startswith("e")
                        }
                    }
                },
            )
        assert "/compare/" in request.url.path
        return httpx2.Response(200, json={"merge_base_commit": {"sha": "b" * 40}, "files": []})

    # The proofs fan out into tasks; their GitHub calls still name the code that read the queue.
    reader: dict[str, object] = {"__name__": "openswe.fake.queue"}
    exec("async def read(repo):\n    return await repo.native_queue('main')", reader)
    read = cast(Callable[[RepoClient], Awaitable[NativeQueueSnapshot]], reader["read"])
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        snapshot = await read(GitHubClient(http).repo("acme", "widgets"))

    assert callers == {"openswe.fake.queue.read"}
    members = [[p.number for p in c.members] for c in snapshot.candidates.values()]
    expected = {None: [[1], [1, 2]], "merged": [[1], [1, 2]], "second": [[1]]}.get(fault, [])
    assert members == expected
    assert not any(entry.stale_head for entry in snapshot.buildable)
    assert snapshot.queue is not None
    disproven = [entry.squash_disproven for entry in snapshot.queue.entries.nodes]
    assert disproven[0] is (expected == [])
    assert disproven[1] is (fault == "second") or fault not in {None, "merged", "second"}


def tree_repo(trees: dict[str, dict[str, dict[str, tuple[str, int]]]]) -> httpx2.MockTransport:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path != "/graphql":
            return httpx2.Response(200, json={"merge_base_commit": {"sha": "b" * 40}, "files": []})
        variables = json.loads(request.content)["variables"]
        answers: dict[str, object] = {}
        for name, expression in variables.items():
            if not name.startswith("e"):
                continue
            revision, directory = expression.split(":", 1)
            listing = trees[revision].get(directory)
            answers[f"t{name[1:]}"] = (
                None
                if listing is None
                else {
                    "__typename": "Tree",
                    "entries": [{"name": k, "oid": o, "mode": m} for k, (o, m) in listing.items()],
                }
            )
        return httpx2.Response(200, json={"data": {"repository": answers}})

    return httpx2.MockTransport(respond)


@pytest.mark.parametrize(
    "fault", [None, "stale_candidate", "outdated_base", "missing_parent", "shared_main"]
)
async def test_native_stacked_squash_uses_the_queued_parent_pr_head(fault: str | None) -> None:
    response = squash_response((101, 102))
    parent, child = response["mergeQueue"]["entries"]["nodes"]
    parent_head = parent["pullRequest"]["headRefOid"]
    child_head = child["pullRequest"]["headRefOid"]
    parent_squash = parent["headCommit"]["oid"]
    child_squash = child["headCommit"]["oid"]
    parent["pullRequest"]["headRefName"] = "parent"
    child["pullRequest"].update(
        baseRefName="parent",
        baseRefOid=parent_head if fault != "missing_parent" else "e" * 40,
        stack={"baseRefName": "main"},
    )
    main = "a" * 40
    trees = {
        revision: {"": {"renamed.py": (blob, 0o100644)} if blob else {}}
        for revision, blob in {
            main: None,
            "b" * 40: None,
            parent_head: "parent",
            parent_squash: "parent",
            child_head: "child",
            child_squash: "parent" if fault == "stale_candidate" else "child",
        }.items()
    }
    if fault == "shared_main":
        for revision in (main, parent_squash):
            trees[revision][""]["settings.py"] = ("main-added", 0o100644)
        for revision in (child_head, child_squash):
            trees[revision][""]["settings.py"] = ("child-edited", 0o100644)
    tree = tree_repo(trees)

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql" and "mergeQueue" in json.loads(request.content)["query"]:
            return httpx2.Response(200, json={"data": {"repository": response}})
        if request.url.path.endswith(f"{parent_squash}...{child_head}") and fault == "shared_main":
            return httpx2.Response(200, json={"merge_base_commit": {"sha": main}})
        if request.url.path.endswith(f"{parent_head}...{child_head}"):
            base = "b" * 40 if fault == "outdated_base" else parent_head
            return httpx2.Response(200, json={"merge_base_commit": {"sha": base}})
        return tree.handler(request)

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), headers={"Authorization": f"Bearer {fault}"}
    ) as http:
        snapshot = await GitHubClient(http).repo("acme", "widgets").native_queue("main")

    assert list(snapshot.candidates) == (
        [parent_squash] if fault else [parent_squash, child_squash]
    )
    assert snapshot.buildable[1].squash_disproven is (fault == "stale_candidate")


@pytest.mark.parametrize("fault", [None, "missing_parent_changes", "old_candidate"])
async def test_stacked_squash_after_parent_leaves_queue(fault: str | None) -> None:
    response = squash_response((102, 103))
    child, _ = response["mergeQueue"]["entries"]["nodes"]
    child["pullRequest"].update(
        baseRefName="parent", baseRefOid=f"{101:040x}", stack={"baseRefName": "main"}
    )
    main = "a" * 40
    head = child["pullRequest"]["headRefOid"]
    squash = child["headCommit"]["oid"]
    if fault == "old_candidate":
        child["baseCommit"]["oid"] = "c" * 40
        child["headCommit"]["parents"]["nodes"] = [{"oid": "c" * 40}]
    parent_change = {"parent.py": ("parent", 0o100644)}
    child_change = {"child.py": ("child", 0o100644)}
    main_change = {"main.py": ("main", 0o100644)}
    trees = tree_repo(
        {
            "b" * 40: {"": {}},
            main: {"": main_change},
            head: {"": parent_change | child_change},
            squash: {"": main_change | child_change | ({} if fault else parent_change)},
        }
    )
    compares: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql" and "mergeQueue" in json.loads(request.content)["query"]:
            return httpx2.Response(200, json={"data": {"repository": response}})
        if "/compare/" in request.url.path:
            compares.append(request.url.path.rsplit("/", 1)[-1])
        return trees.handler(request)

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), headers={"Authorization": f"Bearer orphan-{fault}"}
    ) as http:
        snapshot = (
            await GitHubClient(http).repo("acme", "widgets").native_queue("main", proof_prefix=1)
        )

    assert compares == ([] if fault == "old_candidate" else [f"{main}...{head}"])
    selection = NativeSelection(entries=snapshot.buildable[:1])
    assert (selection.candidate(snapshot) is not None) is (fault is None)
    assert snapshot.buildable[0].squash_disproven is (fault == "missing_parent_changes")


@pytest.mark.parametrize("fault", [None, "lost_main", "stale_head", "deep"])
async def test_squash_proofs_walk_the_whole_tree(
    fault: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openswe.github import http as github_http

    file, folder = 0o100644, 0o040000
    if fault == "deep":
        monkeypatch.setattr(github_http, "_SQUASH_DIRECTORIES", 2)

    def revision(main: bool, pr: bool) -> dict[str, dict[str, tuple[str, int]]]:
        src = {"main.py": ("main" if main else "old", file), "pr.py": ("pr" if pr else "old", file)}
        return {
            "": {"src": ("src-" + str(main) + str(pr), folder), "docs": ("docs", folder)},
            "src": {"lib": ("lib-" + str(main) + str(pr), folder)},
            "src/lib": src,
        }

    squash = revision(fault != "lost_main", fault != "stale_head")
    trees = {
        "b" * 40: revision(False, False),
        "a" * 40: revision(True, False),
        "d" * 40: revision(False, True),
        "c" * 40: squash,
    }
    async with httpx2.AsyncClient(transport=tree_repo(trees)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        assert await repo.squash_includes("c" * 40, "a" * 40, "d" * 40) is (fault is None)


async def test_squash_proofs_after_main_moves_reread_only_the_new_commits() -> None:
    file = 0o100644

    def revision(main: str, pr: str) -> dict[str, dict[str, tuple[str, int]]]:
        return {"": {"main.py": (main, file), "pr.py": (pr, file)}}

    trees = {
        "b" * 40: revision("old", "old"),
        "d" * 40: revision("old", "pr"),
        "a" * 40: revision("main", "old"),
        "c" * 40: revision("main", "pr"),
        "e" * 40: revision("main2", "old"),
        "f" * 40: revision("main2", "pr"),
    }
    listed: list[str] = []
    transport = tree_repo(trees)

    async def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            listed.extend(v.split(":")[0] for k, v in variables.items() if k.startswith("e"))
        return await transport.handle_async_request(request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        assert await repo.squash_includes("c" * 40, "a" * 40, "d" * 40)
        listed.clear()
        assert await repo.squash_includes("f" * 40, "e" * 40, "d" * 40)
    assert sorted(listed) == ["e" * 40, "f" * 40]


@pytest.mark.parametrize("change", ["added", "emptied"])
@pytest.mark.parametrize("correct", [True, False])
async def test_squash_proofs_merge_directories_one_side_lacks(change: str, correct: bool) -> None:

    file, folder = 0o100644, 0o040000

    def revision(*files: str) -> dict[str, dict[str, tuple[str, int]]]:
        if not files:
            return {"": {}}
        return {
            "": {"new": ("new-" + "".join(files), folder)},
            "new": {f: (f, file) for f in files},
        }

    if change == "added":
        base, parent, head, merged = revision(), revision("a"), revision("b"), revision("a", "b")
        wrong = revision("a")
    else:
        base, parent, head = revision("a", "b"), revision("b"), revision("a")
        merged, wrong = revision(), revision("b")
    trees = {
        "b" * 40: base,
        "a" * 40: parent,
        "d" * 40: head,
        "c" * 40: merged if correct else wrong,
    }
    async with httpx2.AsyncClient(transport=tree_repo(trees)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        assert await repo.squash_includes("c" * 40, "a" * 40, "d" * 40) is correct


@pytest.mark.parametrize("unavailable_tree", [False, True])
async def test_an_unanswerable_squash_proof_holds_only_its_own_entry(
    unavailable_tree: bool,
) -> None:
    response = squash_response()
    failed = True

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            payload = json.loads(request.content)
            if "mergeQueue" in payload["query"]:
                return httpx2.Response(200, json={"data": {"repository": response}})
            expressions = [v for k, v in payload["variables"].items() if k.startswith("e")]
            second = response["mergeQueue"]["entries"]["nodes"][1]
            head = second["pullRequest"]["headRefOid"]
            squash = second["headCommit"]["oid"]
            if failed and not unavailable_tree and f"{head}:" in expressions:
                return httpx2.Response(502)
            trees = {}
            for i, expression in enumerate(expressions):
                revision = expression.split(":")[0]
                entries = (
                    [{"name": "pr.py", "oid": "edit", "mode": 0o100644}]
                    if revision in (head, squash)
                    else []
                )
                trees[f"t{i}"] = (
                    None
                    if failed and revision == head
                    else {"__typename": "Tree", "entries": entries}
                )
            return httpx2.Response(200, json={"data": {"repository": trees}})
        return httpx2.Response(200, json={"merge_base_commit": {"sha": "b" * 40}, "files": []})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        snapshot = await repo.native_queue("main")
        assert [[p.number for p in c.members] for c in snapshot.candidates.values()] == [[1]]
        assert snapshot.queue is not None
        assert not any(entry.squash_disproven for entry in snapshot.queue.entries.nodes)

        failed = False
        response = squash_response(main="e" * 40)
        rebuilt = await repo.native_queue("main")
        assert [[p.number for p in c.members] for c in rebuilt.candidates.values()] == [[1], [1, 2]]


async def test_squash_proofs_are_reused_only_by_the_same_credential() -> None:
    seen: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers["Authorization"])
        if request.url.path == "/graphql":
            names = json.loads(request.content)["variables"]
            trees = {
                f"t{n[1:]}": {"__typename": "Tree", "entries": []}
                for n in names
                if n.startswith("e")
            }
            return httpx2.Response(200, json={"data": {"repository": trees}})
        return httpx2.Response(200, json={"merge_base_commit": {"sha": "f" * 40}, "files": []})

    # An installation's rotated token reuses its proofs; another installation or token doesn't.
    credentials = [
        ("one", None),
        ("one", None),
        ("two", None),
        ("ghs_first", 7),
        ("ghs_rotated", 7),
        ("ghs_other", 8),
        ("ghu_person", 7),
    ]
    for token, installation in credentials:
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(respond), headers={"Authorization": f"Bearer {token}"}
        ) as http:
            repo = GitHubClient(http, installation_id=installation).repo("acme", "widgets")
            assert await repo.squash_includes("c" * 40, "a" * 40, "d" * 40)

    proved_with = [
        f"Bearer {token}" for token in ("one", "two", "ghs_first", "ghs_other", "ghu_person")
    ]
    assert seen == [header for header in proved_with for _ in range(2)]


@pytest.mark.parametrize("warmup_fails", [False, True])
async def test_only_lease_holder_warms_proofs_and_reconciles_a_fresh_snapshot(
    monkeypatch: pytest.MonkeyPatch, warmup_fails: bool
) -> None:
    response = squash_response((622 if warmup_fails else 621,))
    entry = response["mergeQueue"]["entries"]["nodes"][0]
    queue = Mock(spec=MergeQueue, id=uuid7(), mode="native", target_branch="main")
    queue.claim.side_effect = [Mock(), None]
    monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=queue))
    snapshot_reads = 0
    proof_reads = 0
    payload = QueueJob(queue_id=queue.id, routing_id=uuid7())

    async def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal snapshot_reads, proof_reads
        if request.url.path == "/graphql":
            data = json.loads(request.content)
            if "mergeQueue" in data["query"]:
                snapshot_reads += 1
                snapshot = httpx2.Response(200, json={"data": {"repository": response}})
                if snapshot_reads == 1:
                    await contender.reconcile(payload)
                    entry["pullRequest"]["mergeable"] = "MERGEABLE"
                    if warmup_fails:
                        return httpx2.Response(200, json={"errors": [{"message": "unavailable"}]})
                return snapshot
            trees = {
                f"t{k[1:]}": {"__typename": "Tree", "entries": []}
                for k in data["variables"]
                if k.startswith("e")
            }
            return httpx2.Response(200, json={"data": {"repository": trees}})
        proof_reads += 1
        return httpx2.Response(200, json={"merge_base_commit": {"sha": "f" * 40}, "files": []})

    @asynccontextmanager
    async def open_repo(_queue: MergeQueue) -> AsyncIterator[RepoClient]:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
            yield GitHubClient(http).repo("acme", "widgets")

    runtime = NativeQueueRuntime(queue.id, 42, open_repo)
    contender = NativeQueueRuntime(queue.id, 42, open_repo)
    await runtime.reconcile(payload)

    assert snapshot_reads == 2
    assert proof_reads == 1
    queue.record_native_snapshot.assert_awaited_once()
    snapshot = queue.record_native_snapshot.await_args.args[0]
    assert len(snapshot.candidates) == 1
    assert snapshot.buildable[0].pull.mergeable == "MERGEABLE"


async def test_native_merge_candidates_skip_squash_proofs() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        return httpx2.Response(200, json={"data": {"repository": native_response()}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        snapshot = await GitHubClient(http).repo("acme", "widgets").native_queue("main")

    assert len(snapshot.candidates) == 3


@pytest.mark.parametrize("method,accepted", [("MERGE", True), ("SQUASH", True), ("REBASE", False)])
async def test_native_queue_accepts_merge_and_squash_methods(method: str, accepted: bool) -> None:
    config = QueueConfiguration(
        mode="native",
        routing_id=uuid7(),
        repository="acme/widgets",
        repository_id=42,
        dispatch_url="https://dispatcher.example/api/v1/merge-queue/dispatch",
        workflow_digest=hashlib.sha256(b"reviewed workflow").hexdigest(),
        check_app_id=456,
        operator_emails=frozenset({"operator@example.com"}),
        policy=QueuePolicy(checks={}, validation=ValidationPolicy(dispatch_actor_id=789)),
    )
    repo = Mock(spec=RepoClient)
    repo.branch_rules = AsyncMock(
        return_value=[
            {
                "type": "merge_queue",
                "parameters": {
                    "merge_method": method,
                    "grouping_strategy": "HEADGREEN",
                    "max_entries_to_build": 5,
                    "max_entries_to_merge": 5,
                    "min_entries_to_merge": 1,
                    "check_response_timeout_minutes": 90,
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "merge-queue", "integration_id": 456}]
                },
            },
        ]
    )
    runtime = NativeQueueRuntime(uuid7(), 42, Mock(), config=config)

    if accepted:
        assert await runtime._timeout(repo) == 5400
    else:
        with pytest.raises(ValueError, match="limits"):
            await runtime._timeout(repo)


async def test_merge_file_matches_git_and_refuses_conflicts(monkeypatch) -> None:
    import subprocess

    base = b"a\nb\nc\nd\ne\nf\n"
    ours, theirs = b"A\nb\nc\nd\ne\nf\n", b"a\nb\nc\nd\ne\nF\n"

    assert await merge_file(base, ours, theirs) == b"A\nb\nc\nd\ne\nF\n"
    run, crashes = subprocess.run, iter([True])

    def crash_once(
        args: list[str],
        *,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = ["sh", "-c", "kill -SEGV $$"] if next(crashes, False) else args
        return run(
            cmd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=env,
            cwd=cwd,
            timeout=timeout,
            check=check,
        )

    monkeypatch.setattr(subprocess, "run", crash_once)
    assert await merge_file(base, ours, theirs) == b"A\nb\nc\nd\ne\nF\n"
    monkeypatch.undo()
    assert await merge_file(base, ours, b"X\nb\nc\nd\ne\nf\n") is None
    assert await merge_file(b"\0a", b"\0b", b"\0c") is None
    assert blob_oid(b"") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


async def test_git_failures_leave_squash_proofs_to_retry(monkeypatch) -> None:
    from openswe.github import http as github_http
    from openswe.github.merge_file import MergeFileError

    calls = 0

    async def flaky(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise MergeFileError("Git timed out on a squash content merge")
        return await merge_file(base, ours, theirs)

    monkeypatch.setattr(github_http, "merge_file", flaky)
    base = b"".join(f"line {i}\n".encode() for i in range(8))
    main, head = b"main\n" + base[7:], base[:-7] + b"head\n"
    merged = await merge_file(base, main, head)
    assert merged is not None
    blobs = {blob_oid(data): data for data in (base, main, head, merged)}
    trees = {
        "b" * 40: base,
        "a" * 40: main,
        "c" * 40: head,
        "d" * 40: merged,
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        if "/git/blobs/" in request.url.path:
            return httpx2.Response(200, content=blobs[request.url.path.rsplit("/", 1)[1]])
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            return httpx2.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            f"t{name[1:]}": {
                                "__typename": "Tree",
                                "entries": [
                                    {
                                        "name": "f.py",
                                        "oid": blob_oid(trees[value.split(":")[0]]),
                                        "mode": 33188,
                                    }
                                ],
                            }
                            for name, value in variables.items()
                            if name.startswith("e")
                        }
                    }
                },
            )
        base_sha = "b" * 40 if request.url.path.endswith("c" * 40) else "a" * 40
        return httpx2.Response(
            200, json={"merge_base_commit": {"sha": base_sha}, "files": [{"filename": "f.py"}]}
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        repo = GitHubClient(http).repo("acme", "widgets")
        assert await repo.squash_includes("d" * 40, "a" * 40, "c" * 40) is None
        assert await repo.squash_includes("d" * 40, "a" * 40, "c" * 40)
    assert calls == 2
