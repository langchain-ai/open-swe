---
name: local-gh-dev
description: Run Robin's backend locally against real GitHub data, signed in with the `gh` CLI instead of a per-machine GitHub App, and drive it over HTTP. Use when asked to run Robin locally, test a backend change against real PRs, trigger a local review or agent run, or when local login fails with "GITHUB_APP_CLIENT_ID not configured".
---

# Local Robin backend on real GitHub data

Robin's UI lives in LangSmith's frontend (`smith-frontend/src/Pages/Robin`) and signs in with your LangSmith session; to use it against a local backend, follow "Use the UI" in docs/DEVELOPMENT.md.
This skill covers the backend on its own, signed in with `gh`.

The backend's per-user reads — the PR list, one PR's details, a PR preview — run on the signed-in person's own OAuth token.
`gh` already holds one, so local development needs no GitHub App: `/dashboard/api/auth/dev-login` turns `gh`'s credentials into a session.
It is refused unless `langgraph dev` is the runtime, and the `ALLOWED_GITHUB_USERS` gate still applies.

## Start it

1. Confirm `gh` is logged in.
   `gh auth status` — if not, `gh auth login`.

2. Check the port.
   The backend wants 2024:

   ```bash
   lsof -nP -iTCP:2024 -sTCP:LISTEN
   ```

   Other worktrees run their own backends and E2E harnesses on 2024.
   Never kill one without asking.
   Use another port instead; the commands below use 2026.

3. Make sure `.env` has these.
   The GitHub App keys are *not* needed; these are:

   | Key | Why |
   |---|---|
   | `DASHBOARD_JWT_SECRET` | signs the session; any random string |
   | `ALLOWED_GITHUB_USERS` | your `gh api user --jq .login` |
   | `POSTGRES_URI` | skips the container step when one is already up |
   | `DASHBOARD_BASE_URL` | `http://localhost:3000`; the `Origin` the CSRF check accepts, which the `curl` calls below send |

   Startup aborts with `ALLOWED_GITHUB_ORGS or ALLOWED_GITHUB_USERS must be configured` when the allowlist is missing.

4. Start the backend.
   `make dev` covers this when 2024 is free and you want its postgres container; otherwise run it directly:

   ```bash
   uv run langgraph dev --no-browser --port 2026 --n-jobs-per-worker 10
   ```

5. Get a session cookie from `gh`:

   ```bash
   curl -sS -c /tmp/osw.txt -o /dev/null 'http://127.0.0.1:2026/dashboard/api/auth/dev-login?redirect_to=/review'
   curl -sS -b /tmp/osw.txt http://127.0.0.1:2026/dashboard/api/me
   ```

## Postgres

`make dev` starts an `open-swe-postgres` container unless `POSTGRES_URI` is set, and fails with a name conflict when another worktree already started one.
Reuse it:

```bash
docker ps --filter name=open-swe-postgres --format '{{.Names}} {{.Status}} {{.Ports}}'
```

It binds `127.0.0.1:5433`, so `POSTGRES_URI=postgresql://postgres:postgres@127.0.0.1:5433/postgres`.

## The App token, and why `gh` covers it

Code paths that want an App installation token rather than the caller's — a published review and its diff, inline review comments, the reviewer trigger — fall back to the `gh` CLI's token under `langgraph dev` (`openswe/github/app.py::_local_dev_token`).
So they work locally, and `503 GitHub App token unavailable` means `gh` is logged out, not that the feature needs an App.

The fallback is gated on the runtime being `langgraph dev`, so it never widens a deployed installation's reach.
**That gate is why a standalone script cannot trigger agent work**: `uv run python -c "...trigger_re_review(...)"` fails with `No GitHub App token available`, because `dev_login_enabled()` is false outside the server.
Drive those paths over HTTP instead (below).

## Running a real agent

Agent and reviewer runs work locally against real models and real sandboxes.
Nothing is stubbed; runs cost money and take minutes.

1. `.env` needs `LANGSMITH_GATEWAY_API_KEY` (or `LANGSMITH_API_KEY`) with `gateway:invoke`.
   Configure provider keys in LangSmith workspace Provider Secrets; Robin never calls providers directly.

2. Expose the backend on a public HTTPS hostname and set `SANDBOX_PUBLIC_BASE_URL` to it (docs/DEVELOPMENT.md, step 3).
   `make tunnel` forwards port 2024 only, so for a real run start the backend on 2024; on another port, run `ngrok http <port> --url https://<domain> --traffic-policy-file examples/ngrok/webhooks-only.yml` instead.
   Every run's sandbox is a LangSmith one that Managed Deep Agents creates, and it reaches the backend for GitHub credentials through a proxy callback at that URL (`sandbox_api_base_url()` in `openswe/utils/dashboard_links.py`).
   A `localhost` or plain-HTTP URL counts as none: the sandbox gets no callback, and its commands reach GitHub without credentials.

3. Get a session cookie, then post the trigger.
   Mutations are CSRF-checked against `DASHBOARD_BASE_URL`, so send a matching `Origin` — without it you get `403 CSRF check failed`:

   ```bash
   curl -sS -c /tmp/osw.txt -o /dev/null 'http://127.0.0.1:2026/dashboard/api/auth/dev-login?redirect_to=/review'
   curl -sS -b /tmp/osw.txt -X POST -H 'Origin: http://localhost:3000' \
     http://127.0.0.1:2026/dashboard/api/reviews/OWNER/REPO/NUMBER/re-review
   ```

   A `{"success": true, "thread_id": "..."}` means the run is queued, not finished.

4. Watch it in the backend log.
   The run is minutes long and the failures worth catching are sandbox provisioning and model auth, so grep for both rather than only for the tool you care about:

   ```bash
   tail -f logs/backend.log | grep -E --line-buffered "sandbox|Traceback|error_detail=[^N]|publish_review"
   ```

5. Reviewer output lands where the UI reads it — findings in reviewer thread metadata, guidance points in `pull_request_guidance`.
   Check the table directly when a page looks empty, to tell "the agent recorded nothing" apart from "the read path is broken":

   ```bash
   docker exec open-swe-postgres psql -U postgres -d postgres \
     -c "SELECT kind, author, summary FROM open_swe.pull_request_guidance"
   ```

A local checkout has never run an agent, so no thread carries the messages that code reading a PR's human turns looks for.
`scripts/seed_local_author_guidance.py` writes them into one thread's checkpoint and links it to a real PR.

Two traps when writing thread state by hand.
`update_state` refuses a thread with no `graph_id`, normally set by its first run — set it yourself with `threads.update`.
And `messages` appends, so an empty list clears nothing and the server will not coerce a `RemoveMessage` arriving as state; re-seeding means deleting the thread and recreating it.

## Rebuilding after a change

Python changes need the backend restarted — `langgraph dev` watches files, but a failed import leaves it down, so check it came back:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:2026/dashboard/api/me
```

`401` is healthy: the server is up and asking for a session.
`000` means it is down — read the backend log.
