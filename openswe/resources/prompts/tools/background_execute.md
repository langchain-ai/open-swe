Start a long-running, non-interactive sandbox command and return immediately.

Prefer this over `execute` for tests, builds, training runs, and commands expected to take longer than ~1–2 minutes.
Don't use it for a server or other process meant to keep running after you answer: `timeout` kills it, and until then the thread waits on a completion that never comes.
Start one detached in `execute` instead (`nohup <command> >/tmp/<name>.log 2>&1 </dev/null &`), then check that it responds.
It shares the worktree: don't start edits, installs, commits, or pushes with it, and don't make them yourself while it runs.
Completion wakes this thread with the result: keep doing other useful work, or end your turn if none remains.
`timeout` kills the command when it ends, even one still making progress, so set it to the longest the command can safely run, with headroom for a slow run.
Before ending your turn on a command that may run longer than 10 minutes, call `schedule_thread_wakeup` for about when it should finish; on that wakeup, if it is still running, check its output with `background_task` and stop it if it is stuck.
Don't `sleep`, poll its status files, or tail its output in `execute` to wait for it: the completion wakes you.
Stop any server or watcher you started only for verification with `background_task` (`action="stop"`) once the check finishes, before your final reply.
Keep it running only if the user needs it for a preview or asked you to leave it running.
Output is capped and saved in the sandbox.
