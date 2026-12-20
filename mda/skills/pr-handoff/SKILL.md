---
name: pr-handoff
description: Send pull request work to the thread that already owns the PR. Read before handing off PR work or starting a thread for an existing PR.
---

# Hand off pull request work

The goal is that each PR's work reaches the one thread that already owns it, usually the thread that implemented it, so two agents never push to the same branch and nobody's running work is lost.
You're done when every PR's work has been sent to its owner, or to a new thread only where no owner exists, and you have told the person which thread got it.

## Find the owner

For each PR, search `list_threads(query=<canonical PR URL>)`, with `all_users=true` when appropriate and permitted, and follow `has_more` to the last page: an owner on a later page is still the owner.
Inspect candidates with `get_thread`.
Prefer the original implementation thread, or one already actively working on the PR.
Reviewer, walkthrough, internal-assignment and duplicate threads are not owners.

A refused or failed lookup means the owner is unknown, not that there is none: report it as unavailable.
An empty result limited by permissions doesn't prove there is no owner either, and access restrictions are never something to work around.

## Send the work

Send a scoped follow-up with `manage_thread(action="send_message")` that says what to change and why, complete enough for that thread to act without this conversation.
If the implementation thread is resolved, reopen it with `unresolve` first.
A busy owner is not a reason to cancel its running work or start a competing thread; the message reaches it as the tool describes.
With several PRs, send each PR's work to its own owner rather than gathering it in one thread.

Use `start_thread` only when lookup finds no suitable thread you can access, or when the user explicitly asks for a separate task.
