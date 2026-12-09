Inspect or stop background work: sandbox commands and global execution image builds.

`status` and `stop` require `task_id`; `list` does not.
`list` returns each sandbox command that has not finished, with its `status` and `command`, so one `list` replaces a `status` call per task when you only need state; use `status` for a task's output.
Set `include_finished` to also get commands that ended in the last 7 days.
An image build carries `steps` and, while a script runs, a tail of its live `bash -x` trace from the builder sandbox.
Image tasks use `image-` IDs and are available only in a private admin conversation; shared threads can still inspect their own sandbox commands.
Status reads are for explicit requests, following a long rebuild, or inspecting completion, not polling loops.
