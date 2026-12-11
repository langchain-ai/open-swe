Start a separate, top-level Robin thread that works on a task in the background, owned by the person you are talking to.
It is its own session in their thread list, not a worker under this conversation.

When the person asks for a "new session", "new thread", "new chat" or "separate task", this is the tool, not `start_async_task`: a worker is part of this conversation's task and reports back here.
If you cannot tell whether they want a separate top-level thread or a worker that reports back here, ask them before starting either.

For PR implementation or fixes, first follow the Task Execution existing-thread lookup and reuse rule.
Start a new task only when no suitable accessible thread is found or the user explicitly requests a separate task; a busy owner is not a reason to create a competing worker.
Dedicated review requests use the review tools instead.

- `title`: a short name for the thread.
- `instructions`: everything the new thread needs, self-contained; it cannot see this conversation.
- `repos`: `owner/name` repositories the task touches.
  The first is the one its sandbox opens in; the others are listed for it to clone.
- `visibility`: `workspace` (default) is visible to the workspace; `private` only to the person.
- `model_id` and `effort`: the model, as a Robin model id (`provider:model`), and reasoning effort the thread runs on from its first run, as `start_async_task` takes them for a worker.
  Omit both for the person's default model when they set one, otherwise Auto; `effort` alone applies to the workspace default model.
  Omitting `effort` takes the model's default; an unavailable model or an effort it does not support is refused with the valid options.

Returns `thread_id` and `dashboard_url`.
Share the link.
When its first run ends, its outcome and final reply come back to this conversation on their own; use `get_thread` only to check progress sooner, and send follow-ups with `manage_thread`.
