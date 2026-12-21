"""Task workers launched as MDA async subagents, made ordinary Open SWE workers.

The coordinator's MDA run launches the worker itself, with deepagents'
``start_async_task``, as a run of the ``open-swe--general-purpose`` graph on a
new thread. That launch forwards the coordinator's run context, so it would run
the worker as the coordinator. Instead:

- ``launch_worker``: the coordinator's run asks for a worker grant, which the
  launch carries in place of its run token. It is refused wherever the thread may
  not delegate: a worker can't launch another.
- ``worker_launched``: once the thread exists, the coordinator registers it as a
  worker of its task, with its own index entry, owner and sandbox access, and hears
  the context of the task its thread now coordinates.
- ``adopt``: the worker's first run exchanges the grant and its thread id for a run
  token of its own; it registers itself if the coordinator has not yet.

From then on the worker is any other worker: its runs, the launched one included,
report through the completion webhook, so task messages, cancellation and result
delivery are the task service's. A launched run that ended before its worker was
registered is settled at registration instead. Settling is safe to repeat.
"""

import logging
from dataclasses import dataclass
from typing import Final
from uuid import NAMESPACE_URL, uuid5

from langgraph.runtime import Runtime
from langgraph_sdk.errors import NotFoundError
from pydantic import BaseModel, JsonValue, TypeAdapter
from runtime_api.endpoint import Handlers
from runtime_api.workers import (
    ADOPT,
    LAUNCH_WORKER,
    WORKER_LAUNCHED,
    Adopt,
    Adopted,
    Launch,
    Launched,
    LaunchReply,
    Worker,
)

from openswe.agent_api.client import start_remote_run
from openswe.agent_api.runs import in_graph_context, run_config
from openswe.agent_api.tokens import RemoteRun, WorkerGrant, sign_worker_grant
from openswe.dispatch import prepare_durable_run
from openswe.middleware.task_coordination import TaskCoordinationMiddleware
from openswe.prompts import prompt
from openswe.tasks import service, store
from openswe.trace_metadata import TRACE_PROJECT_KEY

logger = logging.getLogger(__name__)

_TERMINAL: Final = frozenset({"success", "error", "timeout", "interrupted"})
_json_object = TypeAdapter(dict[str, JsonValue])
_INSTRUCTIONS_MARK: Final = "\x00instructions\x00"


class _Run(BaseModel):
    status: str
    metadata: JsonValue = None
    kwargs: dict[str, JsonValue] = {}
    error: JsonValue = None

    @property
    def ended(self) -> bool:
        return self.status in _TERMINAL


def _assignment(coordinator_thread_id: str, instructions: str) -> str:
    """What a launched worker is first told: its coordinator and the coordinator's instructions."""
    return prompt(
        "tasks/assignment", coordinator_thread_id=coordinator_thread_id, instructions=instructions
    )


def _assigned_instructions(coordinator_thread_id: str, assignment: str) -> str:
    """The coordinator's instructions inside the assignment ``launch`` rendered for them."""
    before, _, after = _assignment(coordinator_thread_id, _INSTRUCTIONS_MARK).partition(
        _INSTRUCTIONS_MARK
    )
    text = assignment.strip()
    if text.startswith(before.lstrip()) and text.endswith(after.rstrip()):
        return text[len(before.lstrip()) : len(text) - len(after.rstrip())].strip() or text
    logger.warning(
        "An async worker's assignment does not match its template",
        extra={"coordinator_thread_id": coordinator_thread_id},
    )
    return text


async def _actor(run: RemoteRun) -> service.Actor:
    """Who the run acts for, resolved as the run's own tools resolve it."""

    async def resolve(runtime: Runtime) -> service.Actor:  # noqa: ARG001
        return await service.Actor.resolve({})

    return await in_graph_context({**run_config(run), "run_name": "worker.actor"}, resolve)


async def launch(run: RemoteRun, body: Launch) -> LaunchReply:
    """A worker grant and assignment for the coordinator's launch, or the worker a replay made."""
    actor = await _actor(run)
    authorized = await service.authorize_async_worker(
        actor, body.tool_call_id, body.instructions, model=body.model_id, effort=body.effort
    )
    if isinstance(authorized, dict):
        return LaunchReply(worker=_json_object.validate_python(authorized))
    # The model as resolved now, so both registrations reserve the worker on the same one.
    grant = WorkerGrant(
        coordinator=run,
        request_id=body.tool_call_id,
        model_id=authorized.model,
        effort=authorized.effort,
        user_requested=body.user_requested,
        inherits_auto=body.inherits_auto and body.model_id is None,
    )
    return LaunchReply(
        grant=sign_worker_grant(grant),
        assignment=_assignment(run.thread_id, body.instructions.strip()),
        model_id=authorized.model,
        effort=authorized.effort,
        inherits_auto=grant.inherits_auto,
    )


async def launched(run: RemoteRun, body: Launched) -> Worker:
    actor = await _actor(run)
    launched_run = LaunchedRun(body.worker_thread_id, body.worker_run_id)
    try:
        worker = await service.register_async_worker(
            actor,
            body.tool_call_id,
            body.worker_thread_id,
            body.instructions,
            model=body.model_id,
            effort=body.effort,
            user_requested=body.user_requested,
            inherits_auto=body.inherits_auto,
        )
    except store.WorkerAlreadyLaunchedError as replay:
        # A replayed launch started this thread too: the coordinator keeps the first worker.
        await launched_run.cancel()
        worker = service.worker_reply(replay.task, replay.delegation)
    else:
        await launched_run.settle_if_ended()
    return Worker(
        worker=_json_object.validate_python(worker), task_context=await _task_context(run)
    )


async def _task_context(run: RemoteRun) -> str | None:
    """The context of the task the coordinator's thread now belongs to: its run was planned
    before. The worker is registered whatever happens here, so a failure only leaves it out."""
    try:
        coordination = await TaskCoordinationMiddleware.for_thread(run.thread_id)
    except Exception:
        logger.warning(
            "Could not read the task a coordinator joined",
            extra={"coordinator_thread_id": run.thread_id},
            exc_info=True,
        )
        return None
    return coordination.context_message()


async def adopt(grant: WorkerGrant, body: Adopt) -> Adopted:
    """The worker's own run token, for the thread MDA launched from the grant's coordinator."""
    actor = await _actor(grant.coordinator)
    # Registered as the coordinator's worker_launched registers it, whichever comes first.
    instructions = (
        _assigned_instructions(grant.coordinator.thread_id, body.instructions)
        if body.instructions.strip()
        else ""
    )
    await service.register_async_worker(
        actor,
        grant.request_id,
        body.thread_id,
        instructions,
        model=grant.model_id,
        effort=grant.effort,
        user_requested=grant.user_requested,
        inherits_auto=grant.inherits_auto,
    )
    invocation_id = (
        body.invocation_id.strip()
        if body.invocation_id and body.invocation_id.strip()
        else str(
            uuid5(
                NAMESPACE_URL,
                f"open-swe:worker-invocation:{body.thread_id}:{body.run_id.strip()}",
            )
        )
        if body.run_id and body.run_id.strip()
        else ""
    )
    prepared = await prepare_durable_run(
        grant.coordinator.assistant_id,
        {
            "configurable": {
                **await service.recipient_config(body.thread_id),
                "origin": grant.coordinator.metadata.get("origin")
                or grant.coordinator.configurable.get("origin"),
                **({"invocation_id": invocation_id} if invocation_id else {}),
            }
        },
        None,
        source="task",
    )
    # The run MDA launched traces where its coordinator's does, so the backend's calls for
    # it do too.
    trace_project = grant.coordinator.metadata.get(TRACE_PROJECT_KEY)
    started = await start_remote_run(
        _json_object.validate_python(prepared["configurable"]),
        metadata=_json_object.validate_python(
            {
                **prepared["metadata"],
                **({TRACE_PROJECT_KEY: trace_project} if trace_project is not None else {}),
            }
        ),
        thread_id=body.thread_id,
        assistant_id=grant.coordinator.assistant_id,
    )
    return Adopted(
        run_token=started.token, catalog=started.catalog, invocation_id=started.invocation_id
    )


@dataclass(frozen=True)
class LaunchedRun:
    """A worker's first run, which MDA started with Open SWE's completion webhook."""

    thread_id: str
    run_id: str

    @property
    def log_extra(self) -> dict[str, str]:
        return {"worker_thread_id": self.thread_id, "run_id": self.run_id}

    async def cancel(self) -> None:
        from openswe.threads.runtimes import RUNTIMES

        try:
            await RUNTIMES.mda.client.runs.cancel(self.thread_id, self.run_id)
        except Exception:
            logger.warning(
                "Could not cancel a replayed launch's second worker run",
                extra=self.log_extra,
                exc_info=True,
            )

    async def settle_if_ended(self) -> None:
        """Settle a run that ended before its worker was registered, which its webhook could not."""
        # The webapp must not import the completion stack at startup.
        from openswe.completion import handle_run_completion
        from openswe.threads.runtimes import RUNTIMES

        try:
            run = _Run.model_validate(
                dict(await RUNTIMES.mda.client.runs.get(self.thread_id, self.run_id))
            )
        except NotFoundError:
            logger.warning("An async worker's launched run is gone", extra=self.log_extra)
            return
        if run.ended:
            await handle_run_completion(
                {
                    "thread_id": self.thread_id,
                    "run_id": self.run_id,
                    "status": run.status,
                    "metadata": run.metadata,
                    "kwargs": run.kwargs,
                    "error": run.error,
                }
            )


# What a coordinator's run calls to launch its workers.
RUN_API: Final = Handlers[RemoteRun]()
RUN_API.serve(LAUNCH_WORKER, launch)
RUN_API.serve(WORKER_LAUNCHED, launched)
# What a launched worker's grant may call, besides reading its coordinator's catalog.
GRANT_API: Final = Handlers[WorkerGrant]()
GRANT_API.serve(ADOPT, adopt)
