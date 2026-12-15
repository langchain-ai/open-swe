---
name: share-a-patch
description: Hand back a code change made in the sandbox as a patch the person applies themselves. Use whenever you changed files in a repository for someone.
---

# Share a patch

1. Review the change: run `git status` and `git diff` in the repository, and drop anything unrelated to the request, such as build output or debug edits.
1. Run the repository's formatter, linters, and the tests covering the change, and note any you could not run and why.
1. Produce the patch with `git diff` against the commit you started from (`git diff HEAD` for uncommitted work, including new files after `git add -N <file>`).
   Name that commit in your reply so the patch applies cleanly.
1. Reply with:
   - one or two sentences on what changed and why;
   - the checks you ran and their results;
   - the patch in a fenced ```diff block, and how to apply it: save it to a file and run `git apply <file>` at the repository's root.
1. If the patch is too long for a Slack message, say so, give the summary and the most important hunks, and offer to split the change into smaller patches.
