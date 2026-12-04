"""Why a thread's sandbox can't serve a run, importable without the sandbox stack."""


class SandboxUnreachableError(RuntimeError):
    """The thread's sandbox did not answer this run.

    Says nothing about whether it will answer the next one — a later run
    reconnects to the same id and may well succeed. It is never resolved by
    creating a replacement: the sandbox holds the agent's only copy of its
    working tree, so a fresh one would discard uncommitted work while the agent
    carried on believing it was still there.
    """

    def __init__(
        self, thread_id: str, sandbox_id: str | None, cause: str, *, reason: str | None = None
    ) -> None:
        self.thread_id = thread_id
        self.sandbox_id = sandbox_id
        # What the sandbox service answered, safe to show the person.
        self.reason = reason
        detail = f"{cause} ({reason})" if reason else cause
        super().__init__(
            f"Sandbox {sandbox_id or '<unknown>'} for thread {thread_id} is unreachable: {detail}"
        )


class SandboxDeletedError(SandboxUnreachableError):
    """LangSmith can't find the thread's sandbox: deleted, or in a workspace Robin's key can't
    see, which it answers the same way. Nothing replaces it, so the thread can never run
    again, and a new thread is the way on; only a sandbox LangSmith's old delete-after-stop
    timer deleted is replaced (``ThreadSandbox.replace_expired``)."""


class SandboxHandedOverError(SandboxUnreachableError):
    """The thread's old sandbox is gone or set aside: its next run starts in a fresh one MDA opens."""
