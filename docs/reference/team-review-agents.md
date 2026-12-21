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
- Robin publishes its primary GitHub review without waiting for team reviews.
  On eligible private, same-repository pull requests, Robin then adds the status of each shadow reviewer that ran and posts supported findings as attributed inline threads.
  Shadow findings do not affect Robin's verdict or approval check, but GitHub can still require the inline threads to be resolved before merging.
- Use internal LangSmith traces to compare runs by team name, requested and returned model, definition commit, and PR head.
  Benchmark replays do not publish.
- Set `mode: inactive` to stop a team reviewer from running and posting.
  Only `shadow` runs today and requires a pinned model.
  `active` and triage are not implemented for team reviewers.
