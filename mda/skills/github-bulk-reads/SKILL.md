---
name: github-bulk-reads
description: Read GitHub data in bulk with fewer API requests to avoid rate limits — CI timing and history, Actions runs, jobs and logs, or many pull requests. Read this before scripting or looping over more than a handful of GitHub API calls.
---

# Bulk GitHub reads

Use list endpoints or batch related lookups instead of making one API request per run, job, or pull request.
This uses fewer requests and reduces the risk of hitting a rate limit midway through a read and getting incomplete results.

## Plan the calls before writing the loop

Count the calls a script will make before running it.
If it is more than about 50, use one of the approaches below instead.

### CI timing and history

- Duration, queue time and outcome of many workflow runs or jobs: use Datadog CI pipeline events when a Datadog integration is connected (find its tools with `search_tools` and `datadog ci pipeline`).
  One aggregate query covers every run, with no GitHub calls.
- Run-level data from GitHub: `gh run list --workflow <file> --json databaseId,status,conclusion,createdAt,updatedAt,headBranch --limit 200` pages 100 runs per call, not one call per run.
- Job-level timing for many runs: one `gh api graphql` query reading `checkSuites { nodes { checkRuns { nodes { name startedAt completedAt conclusion } } } }` for many commits through aliases, instead of `actions/runs/<id>/jobs` per run.
- Logs are per job and cannot be batched: fetch only the few failing jobs you need, never every job's logs.

### Many pull requests

- Lists and fields: `gh pr list` or `gh search prs` with `--json <fields> --limit <n>`, one call for the whole set.
- Details a list doesn't return: one `gh api graphql` query with an alias per pull request (`p1: pullRequest(number: 1) { ... }`), up to about 50 per query.
- Not `gh pr view` once per pull request.

## Write scripts that fail safely

- Make calls one at a time; never run per-item GitHub calls in parallel.
- Stop the whole loop at the first `HTTP 429` (or `HTTP 502` with `callback resolution failed`): every later call fails the same way until the time the error names.
- Check each call's exit status, and never parse a failed call's output as data: error text is not a list of IDs.
- Sample when a trend is enough, such as the last 50 runs rather than every run, and say what you sampled.

## Report partial data

If any call failed or you sampled, say so in the answer: how many items you read out of how many, and which ones are missing.
Never present numbers from a partial read as complete.
If the cap stopped the work, say when it resets and offer to finish then, rather than retrying immediately.
