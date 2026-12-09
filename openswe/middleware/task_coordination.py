from typing import Self

from runtime_api.catalog import TaskContext as LoopTaskContext

from openswe.input_messages import run_context
from openswe.middleware.trace import OpenSWEMiddleware
from openswe.prompts import prompt
from openswe.tasks.store import TaskContext, TaskDelegation, TaskMembership


class TaskCoordinationMiddleware(OpenSWEMiddleware):
    def __init__(self, thread_id: str, context: TaskContext | None) -> None:
        self.thread_id = thread_id
        self.context = context
        # The thread's role, told in the conversation so the system prompt never changes.
        # Outside a task it is only how to delegate; the rest, with the rules for what other
        # task threads write, is told once the thread joins one (``joined_instructions``).
        self.instructions = self._role(joined=context is not None)
        self.joined_instructions = None if context is not None else self._role(joined=True)

    def _role(self, *, joined: bool) -> str:
        return run_context(
            "task-role",
            prompt(
                "tasks/role",
                role=self.context.membership.role if self.context else "coordinator",
                delegation_enabled=self.can_delegate,
                joined=joined,
            ),
        )

    @classmethod
    async def for_thread(cls, thread_id: str) -> Self:
        context = await TaskMembership.delegation_for_thread(thread_id)
        if context is not None and context.membership.role == "worker":
            delegation = await TaskDelegation.get(thread_id)
            if delegation is not None and delegation.cancelled:
                raise PermissionError(
                    "This worker was cancelled; create a new worker for further work"
                )
        return cls(thread_id, context)

    @property
    def is_worker(self) -> bool:
        return self.context is not None and self.context.membership.role == "worker"

    @property
    def can_delegate(self) -> bool:
        return not self.is_worker

    @property
    def coordinator_thread_id(self) -> str | None:
        """A worker's coordinator, whose sandbox the worker works in."""
        return self.context.task.require_coordinator() if self.is_worker and self.context else None

    def task_context(self) -> LoopTaskContext:
        """The thread's role and task, as an MDA run's loop tells the model them."""
        return LoopTaskContext(
            instructions=self.instructions,
            joined_instructions=self.joined_instructions,
            message=self.context_message(),
        )

    def context_message(self) -> str | None:
        """The task's context, as the model is told it."""
        if self.context is None:
            return None
        return prompt(
            "tasks/context",
            task_id=str(self.context.task.id),
            title=self.context.task.title,
            coordinator_thread_id=self.context.task.coordinator_thread_id,
        )
