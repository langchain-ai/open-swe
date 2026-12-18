# Team review agents (shadow only)

A repository opts in by adding `.robin/review-agents/<name>/agent.yaml` and `INSTRUCTIONS.md` to its default branch.
Robin pins the definition to a default-branch commit, not to the pull request under review.

```yaml
owners: ["@org/team"]
paths: ["src/payments/*"]
exclude: ["src/payments/fixtures/*"]
instructions_from: ["docs/review-playbooks/payments.md"]
context_from: ["docs/threat-models/payments/"]
mode: shadow
model: anthropic:claude-sonnet-4-6
```

Use optional `instructions_from` for shared review playbooks and `context_from` for reference material such as threat models.
Paths are relative to the repository root.
Use a `.md` path for a file or a trailing `/` for a folder.
A folder includes only its immediate Markdown files, in filename order.
References use the same default-branch commit as the manifest; they never read the PR head during a review.
No globs, cross-repo references, or script execution.

The 16-Markdown-file per-reviewer limit includes local and referenced files.
Missing, unreadable, and invalid references prevent the affected reviewer from running.

- Each reviewer gets matching text patches from the review’s pinned base and head.
  A rename can match either path, but is omitted if either path is excluded.
  Files without a text patch are omitted.
- Up to eight team reviewers run concurrently without blocking the general reviewer’s model turns.
  After the general review finishes, Robin gives pending shadow work up to five more seconds before cancelling and joining it.
  Each gets one tool-free request with no Robin retry, capped at 2,048 output tokens.
  Standard Gateway fallback still applies.
- Findings stay in internal LangSmith traces with the team name, requested manifest model, model returned by the Gateway, definition commit, and PR head.
  Use these fields to compare runs; the stock reviewer benchmark does not execute team reviewers.
- `inactive` and `active` do not execute.
  Only shadow manifests require a pinned model.
  Shadow findings do not post to GitHub or Slack or affect approval.
  Triage is not executed.
