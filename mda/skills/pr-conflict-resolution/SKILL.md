---
name: pr-conflict-resolution
description: Resolve a PR's merge conflicts, stacked PRs included, and handle an empty diff afterwards. Read before resolving a PR's conflicts or calling it conflict-free.
---

# Resolve pull request conflicts

The goal is a PR that merges cleanly into every branch GitHub checks it against and still carries the change it was opened for, with the person told what was and was not verified.

## Find every branch it conflicts with

GitHub checks a stacked PR's mergeability against the whole stack, including the stack's base branch (usually the default branch), not just its parent.
A clean merge with the parent therefore doesn't make GitHub's `CONFLICTING` or `DIRTY` state stale: some other branch in the stack conflicts, and that is the one to find.

- Fetch the PR's base branch and, for a stack, the stack's base branch, then check the head against each, for example with `git merge-tree --write-tree origin/main HEAD`.
- Resolve conflicts with the PR's target branch using a normal merge commit; push without force.
- If a stacked PR conflicts with the stack base, update the stack from the bottom up, merging each updated parent into its child.
  Don't merge the stack base directly into a child: upstream changes missing from the parent would appear in the child's PR diff.
  If the lower layers aren't in scope, report which PR needs to be updated first.
- After a parent layer changes, recheck every layer above it against its updated parent and against the stack base.
  Review each layer's diff against its updated parent before pushing.

Stop and report a semantic conflict you can't resolve without guessing at someone's intent.

## When no diff is left

After resolving, refresh the target branch and compare the PR head against it with the PR's three-dot diff, for example `git diff --quiet origin/<base>...HEAD`.
If nothing remains, the PR would merge nothing, so stop the merge workflow: don't merge it, request review, or nominate it for approval.
Withdraw any Robin automatic-merge request with `dismiss_human_review_request`, and disable GitHub auto-merge if it is enabled.

An empty diff doesn't show that the target branch already fixed the problem; the resolution may have discarded the change.
Inspect the original change and the target branch before calling the PR superseded.
When feasible, run the original reproduction or a targeted regression test on the target branch, not only on the resolved PR head.
Report that evidence, or say plainly that the original behavior is unverified; unrelated tests passing is not proof.

If the target branch already contains the intended fix, recommend closing the PR as superseded.
Otherwise explain what is missing (the fix or the verification) and propose the concrete next step.
Closing a PR belongs to its author: close it only with the user's explicit authorization.
