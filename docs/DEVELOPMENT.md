# Local Development

Run Robin on your machine: the backend on `http://localhost:2024`, the Managed Deep Agents runtime its threads run on at `http://localhost:2025`, and Slack webhooks arriving through a tunnel.
Robin's web and desktop UI lives in LangSmith's frontend (`../smith-frontend/src/Pages/Robin`); [Use the UI](#use-the-ui) points it at your backend.
Deploying it for a team is the [installation guide](INSTALLATION.md).

These steps run from `open-swe/` in the LangSmith monorepo.
`make dev-mda` builds from `../sdks` and `../scripts`, and the UI is in `../smith-frontend`; none of them is in the public `langchain-ai/open-swe` mirror.

Most UI work only needs the frontend pointed at a deployed dev or staging backend ([Use the UI](#use-the-ui)).
Run the whole stack below when you change the backend or MDA, and start with the web UI: the [desktop app](#desktop-app-experimental) against a local backend also needs a LangSmith OAuth app.

## Prerequisites

- **Python 3.14+** and [uv](https://docs.astral.sh/uv/)
- [LangGraph CLI](https://docs.langchain.com/langsmith/cli) (installed by `uv sync --extra dev`)
- Node 26+ and [pnpm](https://pnpm.io/) for the UI and the desktop app
- Go (the version `../sdks/go/go.mod` names; `mise install` at the repository root gets it): `make dev-mda` builds the `langsmith` CLI from `../sdks/go` and runs `langsmith mda dev` with it (`../scripts/langsmith-mda`), on the Managed Deep Agents SDK in `../sdks/managed-deepagents` ([vendor/README.md](../vendor/README.md))
- Docker, for the local Postgres container (step 5)
- A free [ngrok](https://ngrok.com/) account, so Slack and LangSmith's sandbox proxy can reach your local backend (step 3)
- A Slack workspace where you may create apps, and a GitHub account or organization where you may create a GitHub App
- Optional: the [GitHub CLI](https://cli.github.com/), signed in with `gh auth login`, to [sign in locally](#sign-in-locally-with-the-gh-cli) without a GitHub App

## 1. Install

From `open-swe/` in your monorepo checkout:

```bash
make install                                                 # uv sync --extra dev
(cd .. && pnpm install --frozen-lockfile --filter 'smith-frontend...')   # the UI's dependencies
```

## 2. Create a GitHub App for your machine

Follow [Create a GitHub App](INSTALLATION.md#3-create-a-github-app) in the installation guide with these values, and install it on the repositories you want to test against:

- **Callback URL**: `http://localhost:2024/dashboard/api/auth/callback`.
  This is where GitHub sends the browser when you connect your GitHub account.
- **Webhook**: leave it off (untick **Active**).
  GitHub deliveries do not go to the backend: a deployed MDA's GitHub channel (`<deployment-url>/channels/github/events`) receives them and calls the backend's `/mda/channel-api/*`, which the tunnel from step 3 does not expose.
  Locally, start runs from the UI or Slack instead.

Use a name of your own (GitHub App names are unique), and give it a distinct mention handle (`OPEN_SWE_MENTION_TAGS`) if a shared deployment already answers to `@robin-agent` (or a legacy alias) in the same repositories.

## 3. Tunnel for webhooks

Always run an ngrok tunnel when starting Robin locally.
Slack needs a public HTTPS hostname that stays the same across restarts, and so does LangSmith's sandbox proxy, which asks the backend for a sandbox's GitHub credentials as its commands call GitHub.
Reuse an existing tunnel and its exact configured domain, forwarding to the active backend (normally localhost:2024).
If no tunnel is running, recover the domain from configuration or prior local runtime notes in the primary checkout before starting one; an automatically assigned hostname will not match existing webhook settings.

For a first-time setup, the free ngrok plan gives you a static domain:

1. Sign up at [dashboard.ngrok.com](https://dashboard.ngrok.com/signup) and install the agent (`brew install ngrok`, or the download the dashboard offers).
1. Connect the agent to your account with the `ngrok config add-authtoken …` command shown under **Getting Started → Your Authtoken**.
1. Under **Domains**, claim the free static domain.
   It looks like `<name>.ngrok-free.dev`.
1. Start the tunnel and leave it running while you develop:

   ```bash
   make tunnel NGROK_DOMAIN=<name>.ngrok-free.dev   # or export NGROK_DOMAIN once in your shell
   ```

`make tunnel` runs `ngrok http 2024` on that domain with [`examples/ngrok/webhooks-only.yml`](../examples/ngrok/webhooks-only.yml) as its traffic policy, so only routes that check their own credentials are reachable from the internet: `/webhooks/*` (signed by Slack), `/dashboard/api/sandbox-proxy-callback` (signed by LangSmith) and `/dashboard/api/sandbox-tools/*` (a sandbox's capability).
That restriction is not optional.
Under `langgraph dev` the LangGraph API itself (`/threads`, `/runs`, `/assistants`, `/store`, …) has no authentication at all: the dashboard API checks its session cookie and the webhook endpoints check their signatures, but anyone who can reach port 2024 can read and create threads and runs.
A tunnel that forwards the whole port publishes exactly that.
Everything except the webhooks stays on `http://localhost:2024`.
Check the policy once the backend is up (step 6): `curl https://<name>.ngrok-free.dev/webhooks/slack` answers `{"status":"ok", …}` from the backend, while `/ok` gets ngrok's own 404.
Without the tunnel and `SANDBOX_PUBLIC_BASE_URL` (step 5), sandboxes get no proxy callback: their commands reach GitHub without credentials, and there is no tool channel.

Preserve the existing webhook traffic policy.
For local Slack OAuth, also preserve the callback relay: requests to `/dashboard/api/slack/callback` on the ngrok domain must redirect to `http://localhost:2024/dashboard/api/slack/callback` with the complete query string intact.
The stock webhooks-only policy blocks this path, so reuse the local policy containing that redirect when Slack OAuth is configured.
The callback is a redirect to localhost; dashboard pages and API routes must remain inaccessible through the tunnel.

## 4. Create a Slack app for your machine

Slack delivers events to one URL per app, so a local backend needs its own Slack app rather than the one a shared deployment uses.
Follow [Create the Slack app](INSTALLATION.md#5-create-the-slack-app) in the installation guide with your ngrok domain from step 3, `<name>.ngrok-free.dev`, as `<your-url>` (the manifest supplies the `https://`), and give it a name that says it is yours, for example `robin-<you>`; the bot's handle follows from it.
Copy the four values it lists into `.env` in the next step.

Slack checks the events Request URL against a running backend.
If you create the app before `make dev` is up, open **Event Subscriptions** afterwards and press **Retry**.
The same applies whenever you change `SLACK_SIGNING_SECRET`: restart the backend, then Retry.

## 5. Write `.env`

Create `.env` in the repository root; `langgraph dev` loads it.

```bash
LANGSMITH_API_KEY=""            # LangSmith → Settings → API Keys; also used for sandboxes and trace links
LANGSMITH_TRACING="true"        # trace runs to LangSmith
LANGSMITH_PROJECT=""            # optional project for traces and "View trace" links; default "default"

LANGSMITH_GATEWAY_API_KEY=""    # LangSmith key with gateway:invoke; provider keys live in workspace Provider Secrets

GITHUB_APP_ID=""                # step 2
GITHUB_APP_CLIENT_ID=""
GITHUB_APP_CLIENT_SECRET=""
GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----"   # one double-quoted line, \n between the PEM lines
GITHUB_APP_INSTALLATION_ID=""
DISABLE_ROBIN_APPROVES="true"
ALLOWED_GITHUB_USERS=""         # your GitHub login; required unless ALLOWED_GITHUB_ORGS is set

SLACK_BOT_TOKEN=""              # step 4: OAuth & Permissions → Bot User OAuth Token (xoxb-...)
SLACK_SIGNING_SECRET=""         # Basic Information → App Credentials
SLACK_BOT_USER_ID=""            # the bot's member id (bot profile → ⋮ → Copy member ID)
SLACK_BOT_USERNAME=""           # the bot's handle, e.g. robin_you
SLACK_PUBLIC_BASE_URL="https://<name>.ngrok-free.dev"  # your existing domain from step 3; used by Slack OAuth and the admin manifest
SANDBOX_PUBLIC_BASE_URL="https://<name>.ngrok-free.dev"  # the same domain; LangSmith's sandbox proxy calls back there for GitHub credentials
LANGSMITH_SANDBOX_ENDPOINT=""   # optional: the LangSmith whose sandboxes the backend uses; defaults to LANGSMITH_ENDPOINT
LANGSMITH_SANDBOX_API_KEY=""    # optional: a key in that LangSmith; defaults to LANGSMITH_API_KEY
LANGSMITH_SANDBOX_WORKSPACE_ID="" # optional: the workspace there; defaults to the key's own

TOKEN_ENCRYPTION_KEY=""         # openssl rand -base64 32  (encrypts stored GitHub and Slack tokens)
DASHBOARD_JWT_SECRET=""         # openssl rand -hex 32     (signs the session cookie and OAuth state)
CONFIGURED_ADMINS=""            # your GitHub login or email; admins see the Admin pages

POSTGRES_URI=""                 # local dev defaults to localhost:5433; set this to use another database

MDA_RUNTIME_URL="http://localhost:2025"   # `make dev-mda`; the backend refuses to start without it
REMOTE_RUNTIME_TOKEN_SECRET=""  # openssl rand -hex 32     (signs the run tokens Managed Deep Agents calls back with)
RUN_COMPLETE_WEBHOOK_SECRET=""  # openssl rand -hex 32     (authenticates MDA's run-complete webhook)
COMPLETION_WEBHOOK_URL="http://localhost:2024/webhooks/run-complete"  # `langsmith mda dev` calls it as each run ends
MDA_SERVICE_SECRET=""           # optional: the same value as mda/.env's; verifies MDA channels' calls to /mda/channel-api/*
```

Without the webhook pair, a thread reads as running until the backend's reconcile job finds it, up to two minutes after its run ends.
A localhost `COMPLETION_WEBHOOK_URL` is used only while `MDA_RUNTIME_URL` is localhost too: `langsmith mda dev` allows loopback webhooks, and a deployed MDA refuses them.

Every Robin thread runs its model loop on Managed Deep Agents, from the project in `mda/`.
Locally that is `make dev-mda` on port 2025, which reads its own `mda/.env` ([mda/README.md](../mda/README.md#run-locally)):

```bash
OPEN_SWE_BACKEND_URL="http://localhost:2024"
LANGSMITH_API_KEY=""            # an API key; a `langsmith auth login` OAuth profile does not work here
LANGSMITH_GATEWAY_API_KEY=""    # the same Gateway key as .env
MDA_SERVICE_SECRET=""           # the same value as .env, when testing GitHub, Linear or Slack channels
```

Unset `ANTHROPIC_BASE_URL` in the shell that runs `make dev-mda` if another tool sets it.
When the backend's sandboxes live in another LangSmith (`LANGSMITH_SANDBOX_ENDPOINT` above), set the same `LANGSMITH_SANDBOX_ENDPOINT`, `LANGSMITH_SANDBOX_API_KEY` and `LANGSMITH_SANDBOX_WORKSPACE_ID` in `mda/.env` too, so MDA opens each thread's sandbox there.

`LANGGRAPH_URL` defaults to `http://localhost:2024`, and `DASHBOARD_BASE_URL` / `DASHBOARD_API_BASE_URL` default to it, so none of the three is needed locally.
Keep them on localhost when setting `SLACK_PUBLIC_BASE_URL` and `SANDBOX_PUBLIC_BASE_URL` to the tunnel.
Model calls require a [LangSmith Gateway](INSTALLATION.md#4-model-providers-and-api-keys) credential (`LANGSMITH_GATEWAY_API_KEY`, falling back to `LANGSMITH_API_KEY`) with `gateway:invoke`.
Direct provider keys are not used.
How the running model is chosen is covered in the same section.
Linear, if you use it, comes from the [Linear](INSTALLATION.md#linear) section of the installation guide, with your ngrok domain as the URL.

Robin needs a PostgreSQL database for its own tables, and `langgraph dev` does not provide one: it keeps LangGraph's threads and Store in memory, so the platform's Postgres is not there locally.
In LangGraph's `local_dev` runtime, Robin defaults `POSTGRES_URI` to `postgresql://postgres:postgres@127.0.0.1:5433/postgres`; `make dev` runs the matching `postgres:16` container named `open-swe-postgres` when no explicit value is set.
Docker Compose binds the container to loopback only and keeps its data in the `open-swe-postgres` volume, so stopping or removing the container preserves your local users, integration bindings, and settings.
`make postgres` starts it on its own; use `docker compose down` to stop it.
Set `POSTGRES_URI` to skip the container and use any database you can create schemas in — see [Analytics storage](INSTALLATION.md#1-create-the-deployment) for what startup migrations create there, including the repository, user, and integration-binding tables.


`TEST_ANALYTICS_POSTGRES_URI` is the same thing for the test suite, and only for it: the tests that exercise those tables migrate one template database per test process, clone a throwaway database from it for each test, and drop both afterwards.
The role therefore needs `CREATEDB`; the `postgres` superuser of a throwaway container is simplest (`docker run -d -p 5439:5432 -e POSTGRES_PASSWORD=postgres postgres:16`, then `postgresql+asyncpg://postgres:postgres@localhost:5439/postgres`), or grant it with `ALTER ROLE <user> CREATEDB`.
Use a separate server from the one `make dev` uses.
Unset, every such test skips rather than fails, so a run without it proves less than it appears to; CI sets it, so a regression in that code is caught there either way.

## 6. Run

`make dev` refuses to start while something else listens on port 2024, and names the process.
When switching worktrees, stop the previous backend gracefully and wait for it to release port 2024 before starting the replacement.
Prepare the [worktree state](#langgraph-state-across-worktrees) before startup.

```bash
make tunnel NGROK_DOMAIN=<name>.ngrok-free.dev   # terminal 1 (step 3)
make dev                                        # terminal 2: langgraph dev on http://localhost:2024 (starts the Postgres container first)
make dev-mda                                    # terminal 3: Managed Deep Agents on http://localhost:2025, where every Robin thread runs
```

`langgraph dev` serves the graphs and the FastAPI app on port 2024.
It reloads on code changes only: after editing `.env`, restart it.
Opening `http://localhost:2024` in a browser shows only a notice that the UI moved; use the UI as below.

| Endpoint | Purpose |
|---|---|
| `POST /webhooks/slack`, `POST /webhooks/slack/interactivity` | Slack events and Block Kit interactions |
| `POST /webhooks/run-complete` | MDA reporting that a run ended |
| `POST /mda/channel-api/{endpoint}` | MDA channels asking for what needs Robin's data (`runtime_api.linear`, `runtime_api.github`) |
| `GET /dashboard/api/auth/login`, `GET /dashboard/api/auth/callback` | GitHub login |
| `/dashboard/api/*` | The API the UI calls |
| `GET /ok`, `GET /health` | Health checks |

> `make run` serves the FastAPI app alone with uvicorn on port 8000, without the LangGraph runtime.
> Nothing that creates runs works there; use `make dev`.

### Use the UI

The UI is a page of LangSmith's frontend, and it signs you in to your backend with your LangSmith session: the backend checks that credential against `LANGSMITH_ENDPOINT`.
So set `LANGSMITH_ENDPOINT` and `LANGSMITH_API_KEY` in `.env` to the LangSmith the frontend targets, and the same workspace you sign in to there (for `start:remote-dev`, `LANGSMITH_ENDPOINT="https://dev.api.smith.langchain.com"`).

```bash
cd ../smith-frontend
VITE_ROBIN_ENABLED=true DASHBOARD_API_URL=http://localhost:2024 pnpm start:remote-dev
```

Sign in to LangSmith at `http://localhost:3000` and open Robin (`/o/<org-id>/robin`).
The dev server proxies `/dashboard/api/*` to `DASHBOARD_API_URL` with your LangSmith credential and without cookies.
For UI-only work, point `DASHBOARD_API_URL` at a deployed dev or staging backend instead and skip the rest of this guide; tasks you start there are real runs on that deployment.

## 7. Verify it works

Before reporting readiness, verify `/ok` on localhost, open the UI in a browser, and check tunnel forwarding and the OAuth callback redirect.

**UI.**
Open Robin in the UI from step 6 and you should land signed in.
With your login in `CONFIGURED_ADMINS`, the **Administration** pages appear.
Set **Admin → Defaults → Default repository**, then start a task from the composer.

**Slack.**
With the tunnel running and the Request URL verified, invite your bot to a channel and mention it: `@robin_you what's in the repo?`.
It replies in a thread; ngrok's inspector at `http://localhost:4040` shows the event arriving.

**GitHub.**
GitHub-triggered runs (mentions on issues and pull requests) do not reach a local backend: GitHub delivers to a deployed MDA's GitHub channel, whose calls to `/mda/channel-api/*` the tunnel does not forward (step 2).
Test those flows on dev or staging after merging.

Use **Defaults** (`/admin`) for global behavior and sandbox configuration, and **Integrations** (`/admin/integrations`) to bind repositories and configure listening Slack channels and their per-channel instructions.
Bindings do not select different execution settings; see [Defaults, routing, and sandbox images](reference/execution.md).

**Channel name rules.**
Add one under **Integrations** with **Start listening** → **Channels named…**; see [channel name rules](INSTALLATION.md#5-create-the-slack-app).
A rule's kickoff run is dispatched straight from the Slack webhook on the main `agent` graph, so `make dev` and `make dev-mda` are all that is needed.

Record the worktree, process IDs, fixed tunnel domain, and state location in ignored `logs/local-dev/` notes in the primary checkout so the next session can reuse them.

## Backend API documentation

[`swagger.json`](../swagger.json) is the generated OpenAPI 3.1 schema for the custom FastAPI backend (`openswe.webapp:app`).
Import it into an OpenAPI 3.1-compatible viewer.
After local setup, `make run` serves interactive documentation at `http://localhost:8000/docs` and the live schema at `/openapi.json`; this server does not include the LangGraph runtime or support creating runs.

Regenerate the checked-in schema with `make swagger` after changing backend routes or models.
The checked-in file can lag the running backend; use its live schema when inspecting deployed routes.
Some request/response schemas and authentication requirements are not yet documented.
LangGraph runtime endpoints such as `/runs`, `/threads`, and `/assistants` are not included.

## LangGraph state across worktrees

`langgraph dev` persists local threads, checkpoints, and Store data under `.langgraph_api` in its working directory.
Preserve existing local data when moving development to a new worktree unless you want a clean start.

The repository's [`.worktreeinclude`](../.worktreeinclude) includes the root `.langgraph_api` directory.
[Local Codex-managed worktrees](https://learn.chatgpt.com/docs/environments/git-worktrees#copy-ignored-local-files-into-managed-worktrees) copy matching ignored files when they are created.
Stop the source backend gracefully so it flushes persistence, and back up its state before creating the worktree.
This is a snapshot, not ongoing synchronization.

Codex skips source symlinks and preserves files already present in the destination.
Create the worktree from the primary checkout containing the actual state directory.
For worktrees created with `git worktree add`, or when the source is a symlink, copy the stopped primary checkout's entire `.langgraph_api` directory manually, including hidden files.
Preserve any existing destination state rather than overwriting it automatically.

For one continuous local instance across worktrees, link `.langgraph_api` to the primary checkout's state directory instead of copying it.
Only one backend may use that shared directory at a time; restart from the desired worktree to switch code.
Independently copied state diverges after creation and also retains schedules and integration settings, so avoid running multiple copies against the same live integrations, which can duplicate background work.

Keep state, backups, and environment files ignored by Git.
Reuse the existing local environment, including its token-encryption settings, without printing credentials.
`.worktreeinclude` copies local state into worktrees; it does not add that state to version control.

## Sign in locally with the `gh` CLI

The dashboard's per-user reads — the PR list, one PR's details, a PR preview — run on the signed-in person's own OAuth token, and the `gh` CLI already holds one.
`GET /dashboard/api/auth/dev-login` stores it and mints the session, so a machine-local GitHub App (step 2) is only needed for the App-backed endpoints.
With no `GITHUB_APP_CLIENT_ID` configured, **Continue with GitHub** redirects here on its own; `/dashboard/api/auth/dev-login?redirect_to=/agents/reviews` skips the page.

It is refused with a 404 outside `langgraph dev`, which is the only runtime reporting the `local_dev` API variant, and the `ALLOWED_GITHUB_USERS` allowlist still applies — set it to your own login.
`DASHBOARD_JWT_SECRET` signs the session.

What still needs the App, and answers `503 GitHub App token unavailable` without one: a published review and its diff, inline review comment reads and writes, and the webhook flows.
The reviews list and each PR's preview read as you, so they work.

The `local-gh-dev` skill in `.claude/skills/` walks through the whole loop, including the port and Postgres conflicts between worktrees.

## Pre-release testing (LangChain maintainers)

Robin is developed in LangChain's internal monorepo, so pull requests in this repository are not previewed.
Dev and staging follow `main` and are for post-merge testing.
Each has two addresses, because its pages are mounted in LangSmith and not served by its backend.
Staging's are:

| | Address |
|---|---|
| Backend: the API and sign-in | `https://a-robin-st-production-e9d46-e84b9a36d9105b69828bfec418186664.staging.langgraph.app` |
| Pages | `https://beta.smith.langchain.com/o/8f32dc68-61a1-439c-81d3-33511ef55527/robin` |

Dev's are not listed here; ask a maintainer for them.
Give the backend to anything that calls Robin's API, such as `DASHBOARD_API_URL` above; open threads and reviews under the pages address.
The backend serves no pages, so a thread link built from it does not open.
A deployment names its own pages in `dashboard_link_base_url` of `GET /dashboard/api/desktop/environments`, which needs no sign-in.
The earlier `staging.robin.langchain.dev` and `preview.robin.langchain.dev` hosts are retired and no longer resolve.
For local UI iteration against a deployed backend, see [Use the UI](#use-the-ui).

## Desktop app (experimental)

The Electron app in `desktop/` runs the UI built from `../smith-frontend` (`pnpm --dir ../smith-frontend run build:robin-desktop`).
`make desktop` builds that bundle and starts the app against `http://localhost:2024`; set `OPEN_SWE_BACKEND_URL` to use a deployed backend instead.

```bash
make desktop                                                   # against your local backend
OPEN_SWE_BACKEND_URL=https://your-backend.example.com make desktop   # against a deployed one
```

Desktop sign-in always goes through LangSmith OAuth, so the `gh` [dev login](#sign-in-locally-with-the-gh-cli) does not serve it:

- the app always opens `/dashboard/api/auth/login?desktop=true&desktop_handoff=…` (`desktop/src/config.cts`);
- `auth_login` (`openswe/dashboard/auth_routes.py`) skips the dev-login fallback for `desktop=true`, and dev-login issues no desktop handoff code;
- `/dashboard/api/auth/desktop/langsmith-access` needs a stored LangSmith OAuth grant.

Against a deployed dev or staging backend, nothing more is needed: sign-in uses that deployment's LangSmith OAuth app and returns to the app on a loopback callback (`http://127.0.0.1:<port>/callback`).
That is the easier way to work on `desktop/` or the Robin UI.

Against a local backend, create a LangSmith OAuth app with `http://localhost:2024/dashboard/api/langsmith/callback` as its redirect URI, and add it to `.env`:

```bash
LANGSMITH_OAUTH_CLIENT_ID=""
LANGSMITH_OAUTH_CLIENT_SECRET=""
LANGSMITH_CONNECTION_URL="https://dev.api.smith.langchain.com"   # only when the OAuth app is in dev LangSmith (staging: https://beta.api.smith.langchain.com)
```

Then run the backend stack (`make dev`, `make dev-mda`, and `make tunnel` for agent runs) and `make desktop`.
`pnpm --dir desktop run pack` creates an unpacked application and `pnpm --dir desktop run dist` an installer.
Packaged builds ask for the organization's backend URL on first launch and never default to the maintainers' deployment.

## Profiling thread load and streaming

The dashboard records three performance spans, in every build, with the same code path locally and in production (`../smith-frontend/src/Pages/Robin/src/lib/perf/`):

| Span | Starts | Steps | Ends |
|---|---|---|---|
| `thread_load` | The navigation to `/agents/:threadId` (or the document's time origin on a full page load, `cold=true`) | `detail` (thread summary, `GET /threads/:id`), `hydrate` (SDK state fetch, `GET /threads/:id/state`), `paint` | First frame after the transcript rendered. In the stream view the span stays `open` until the thread's reads settle (at most 10 s later), so run lookups that answer after the paint still count, and it still ends at that frame. |
| `thread_list_load` | A sidebar list mounts, its filters change, or a folder opens | `data`, `paint` | After a frame with the list or its error state; `scope` distinguishes `pinned`, `recents`, `repositories`, and `folder`, `cached` distinguishes warm loads, `items` counts results, and `outcome` distinguishes success/error. Background refreshes and pagination do not start another span. |
| `agent_run` | Pressing send (`joined=true` when the run was started elsewhere, e.g. a queued message) | `accepted`, `first_event`, `generation_start` (first assistant message, so the run is visibly producing thinking or a tool call), `first_text` (first streamed assistant text) | The run's streaming phase ends (`reason`: success, error, interrupt, stopped) |

Each span carries attributes: request time-to-first-byte and the backend's `Server-Timing` phases for the detail and state requests (`detail_srv_thread_get_ms`, `state_srv_get_state_ms`, …), the SDK state read's download after its headers and its parse (`state_body_ms`, `state_parse_ms`), the SDK's lookups for a run (`running_lookup_1_ms` sent with the state read, `running_lookup_2_ms` after it, `pending_lookup_ms`), whether the transcript painted from a cache before its read answered (`thread_cache_hit`), whether the detail came from the sidebar cache, message and chunk counts, time spent in `streamMessagesToUi` (`build_ms`), protocol event and text-delta counts, the lag between the server's event timestamp and receipt (`lag_avg_ms`, includes clock skew, read as a trend), and, in development builds only, React commit time for the transcript while streaming (`commit_ms`).

**Locally.**
Spans print to the console in dev builds (`[perf] thread_load 812ms — detail 120 · hydrate 640 · paint 812`).
Open a thread with `?perf=1` for an overlay listing recent spans with a copy-as-JSON button (`?perf=0` hides it again; the flag persists in `localStorage`).
`window.__openSwePerf.spans()` and `.export()` return the same data for scripts and Playwright.
Every span is also a User Timing mark and measure named `osw:*`, so it appears on the Timings track of the Chrome Performance panel next to long tasks and network requests, which is where to look once a span says *what* is slow.
Compare cold and warm loads separately (`cold`, `detail_cached`), and reload a few times per change: single samples are noisy.

**In production.**
With Datadog RUM configured, ended spans are sent as custom duration vitals named `thread_load`, `thread_list_load`, and `agent_run`, attributes in the vital context and `client` (`web` or `desktop`) in the global context.
Use `@type:vital @vital.name:thread_list_load @context.client:desktop` for desktop list loading, and replace the vital name with `thread_load` for opening an individual thread.
Filter list measurements by `@context.outcome:success` and compare each `@context.scope` separately.
`thread_load` and `agent_run` carry `thread_source`, the backend that actually served the thread: `stream` (the SDK's `useStream` over the thread's state, the default) or `use_transcript` (the Agent Server's transcript API).
Use `@type:vital @vital.name:thread_load @context.thread_source:stream` for useStream loads, and swap in `use_transcript` to compare.
Spans completed before RUM finishes initializing are replayed from the bounded local buffer.
Desktop RUM sessions use local storage because the `robin://app` origin cannot use ordinary browser session cookies; web sessions retain the SDK's cookie default.
Abandoned spans (navigated away, hydration failed) stay local only.
The backend side of the same picture is the `Server-Timing` header on `GET /dashboard/api/threads/{id}` and `/state` (logged as `thread state timings`) and the `open_swe_dashboard_thread_ttft` histogram, which measures the same thing as `first_text` rather than the first token of any kind.

For "how long until the agent answers", read `@context.step_generation_start_ms`; `@context.step_first_text_ms` sits after the opening tool calls and is much larger.

**Desktop diagnostics.**
Installed builds keep *View → Toggle Developer Tools* and add *Help → Save Diagnostics Report…*, which writes the renderer's recent console output, the main process's warnings, app and OS versions, and the exported perf spans to a text file, with session cookies, bearer tokens and provider keys redacted.
Ask users to attach that file to a report.

## Make targets

| Target | What it does |
|---|---|
| `make dev` | `langgraph dev` on port 2024: graphs, webhooks, and the API the UI calls |
| `make dev-mda` | `langsmith mda dev` on port 2025: the Managed Deep Agents runtime every Robin thread runs on |
| `make dev-ui`, `make web`, `make build-dashboard` | The `ui/` shell, which only redirects page loads to the UI's new home; not needed for local development |
| `make tunnel NGROK_DOMAIN=…` | `ngrok http 2024` on your static domain, exposing only `/webhooks/*` and the sandbox callbacks |
| `make run` | The FastAPI app alone on port 8000, no LangGraph runtime |
| `make desktop` | Builds the desktop UI from `../smith-frontend` and starts the Electron app against a backend on port 2024 |
| `make install` | `uv sync --extra dev` |
| `make postgres` | Starts the local Postgres container on its own |
| `make test [TEST_FILE=tests/…]` | `pytest -vvv` on `tests/` or the given path |
| `make lint`, `make format`, `make format-check` | ruff check and format (`format` rewrites files) |
| `make typecheck` | `ty check openswe tests` |

## Troubleshooting

### Webhook not receiving events

- The tunnel must be running (`make tunnel`) against port 2024, and the Slack app's URLs must use your ngrok domain.
  Do not swap in a tunnel that forwards the whole port; see step 3.
  ngrok's inspector at `http://localhost:4040` shows what arrived.
  With the webhooks-only policy, ngrok itself answers 404 for anything outside `/webhooks/*`, so test with `/webhooks/slack`, not `/ok`.
- Restart the backend after changing `.env`: `langgraph dev` reloads on code changes only, so a new `SLACK_SIGNING_SECRET` is not picked up until then, and every delivery is rejected as `Invalid signature` in the meantime.
  Slack then needs **Retry** on its Request URL under **Event Subscriptions**.
- Webhook secrets are required: without `SLACK_SIGNING_SECRET`, every request to `/webhooks/slack` is rejected with 401.
- GitHub mentions never reach a local backend; see step 7.

### UI sign-in fails

- 401 from `/dashboard/api/*`: the backend could not verify your LangSmith session.
  `LANGSMITH_ENDPOINT` and `LANGSMITH_API_KEY` in `.env` must point at the same LangSmith, and workspace, that the frontend signs you in to.
- 403 `Your LangSmith workspace is not authorized`: you are signed in to a different workspace than the backend's key belongs to.
- `DASHBOARD_BASE_URL not configured` on Sign in with Slack: the backend does not know where the UI is; set `DASHBOARD_BASE_URL` to the origin you open it on.
- Admin pages 403: add your GitHub login or email to `CONFIGURED_ADMINS`.

For sandbox, token-encryption, and "agent not responding" problems, see the installation guide's [Troubleshooting](INSTALLATION.md#troubleshooting).
