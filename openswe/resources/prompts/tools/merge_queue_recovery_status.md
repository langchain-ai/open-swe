Read this thread's current merge queue recovery status.
For a run acting for the configured operator, return exact members and heads, candidate/base, attempt IDs, evidence including workflow run IDs, previous decisions, remaining budgets, queue pause ownership, and pending notification IDs and text.
Use existing GitHub log, artifact, diff, and infrastructure read tools for further evidence.
Other authenticated senders in the bound Slack conversation receive a limited summary with `read_only: true`: batch state, PR numbers, attempt states and deadlines, remaining attempts, and whether the queue is paused.
Answer from that summary; full diagnostic details and recovery actions require the configured operator.
The recovery thread, current settings, and Slack binding are verified for every caller.
Non-operators must also be speaking through that exact Slack conversation; caller-supplied identities grant nothing.
