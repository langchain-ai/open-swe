Open a GitHub pull request using the thread’s credential scope.

Use this to OPEN a NEW pull request instead of `gh pr create` so authorship and repository-access checks are enforced.
The PR normally opens as the thread’s owner or as the GitHub App on a system-owned thread.
Follow the current channel instructions on when to implement or open a PR; if they require investigation and a human choice, a bug report alone does not authorize PR creation.
In a shared Slack thread, use the authenticated requester's linked GitHub authorization, including the clicker's for an option click.
Moving a Slack thread does not transfer its owner's authority.
A Slack background completion may finish an existing explicit PR request as the recorded requester who started the work.
Missing authorization fails without falling back to another person or the bot.
When a Slack thread has no signed-in requester, such as work an allowed bot started, this posts an **Open draft PR** button in the thread instead and returns `handoff_offered: true`.
A teammate with a linked GitHub account clicks it to open the draft as themselves; don't retry or open the PR another way.

Push your branch with `git push origin <branch>` BEFORE calling this.
The `Made by [Robin]` footer is appended to the body here, naming the thread and the model that opened the PR; do not write one yourself.

For everything else — updating an existing PR, marking it ready for review, commenting, reading status — keep using `gh`.
If a PR already exists for the branch, this returns that PR's URL without creating a duplicate; switch to `gh pr edit` for updates.

Args:
- owner: Repository owner/org (e.g. "langchain-ai").
- repo: Repository name (e.g. "open-swe").
- head: The branch with your changes (already pushed to origin).
- base: The branch you want to merge into (e.g. "main").
- title: PR title.
- body: PR description (Markdown).
- draft: Requested draft status.
  The authenticated user's dashboard preference overrides this value for newly created PRs; existing PRs are returned unchanged.
- retitle_thread: Retitle this thread to the new PR's title by default, unless a person has renamed it.
  Set False to preserve its title; returning an existing PR does not retitle the thread.

Returns: On success: {"success": True, "created": bool, "url": str, "number": int, "author": str}.
``created`` is False when an open PR already existed.
On failure: {"success": False, "error": str}, where ``error`` states what failed and quotes the request, status, headers, and body GitHub actually returned — read it and decide what to do next.

Public listening-channel PRs use the requester’s linked GitHub authorization and repository access, without falling back to the App, and follow the requester’s draft preference.
A human other than the requester must validate and approve; preserve the repository’s review policy.
