# Robin Local Development Guide

This guide covers setting up a local development environment for Robin on **Web** and **Desktop**.

> **Recommendation:** Most developers should use the **Web setup** below.
> Running the **Desktop app against a local backend** requires creating a LangSmith OAuth application (`LANGSMITH_OAUTH_CLIENT_ID` and `LANGSMITH_OAUTH_CLIENT_SECRET`).
> If you do not have the ability to create a LangSmith OAuth app, use the Web setup (or point a local Desktop build at a deployed dev/staging backend).

## Prerequisites

- **Python 3.14+** and [uv](https://docs.astral.sh/uv/)
- **Node 26+** and [pnpm](https://pnpm.io/)
- **Docker** (for the local `postgres:16` container on `127.0.0.1:5433`)
- **Go** matching `sdks/go/go.mod` (`mise install` from the `langchainplus` root installs it; `make dev-mda` builds `../scripts/langsmith-mda` with it)
- **[ngrok](https://ngrok.com/)** with a free static domain (`<name>.ngrok-free.dev`) for Slack webhooks and LangSmith sandbox proxy callbacks
- **[GitHub CLI (`gh`)](https://cli.github.com/)** signed in (`gh auth login`), if using the local `dev-login` shortcut without a GitHub App

## 1. Install dependencies

From `open-swe/`:

```bash
make install      # uv sync --extra dev
pnpm install
```

If you are developing the web UI or building the desktop UI bundle, also ensure `smith-frontend` dependencies are installed from the monorepo root:

```bash
pnpm install --frozen-lockfile --filter 'smith-frontend...'
```

## 2. Configure the local backend and MDA runtime

Both local Web (against a local backend) and local Desktop share the same backend (`:2024`), Postgres (`:5433`), MDA runtime (`:2025`), and ngrok tunnel.

### `open-swe/.env`

Create `open-swe/.env` (`langgraph dev` loads it; restart `make dev` after edits):

```bash
# Required: Managed Deep Agents runtime (backend refuses to start without these)
MDA_RUNTIME_URL="http://localhost:2025"
REMOTE_RUNTIME_TOKEN_SECRET=""     # openssl rand -hex 32

# Required: Session & token encryption + access allowlist
TOKEN_ENCRYPTION_KEY=""            # openssl rand -base64 32
DASHBOARD_JWT_SECRET=""            # openssl rand -hex 32
ALLOWED_GITHUB_USERS="<your-github-login>"
CONFIGURED_ADMINS="<your-github-login>"

# Required: LangSmith & LLM Gateway (direct provider keys are not used)
LANGSMITH_API_KEY=""
LANGSMITH_GATEWAY_API_KEY=""       # key with gateway:invoke (falls back to LANGSMITH_API_KEY)
LANGSMITH_TRACING="true"

# Required for real agent runs (sandbox proxy callbacks) and webhooks
SANDBOX_PUBLIC_BASE_URL="https://<name>.ngrok-free.dev"
SLACK_PUBLIC_BASE_URL="https://<name>.ngrok-free.dev"
RUN_COMPLETE_WEBHOOK_SECRET=""     # openssl rand -hex 32
COMPLETION_WEBHOOK_URL="http://localhost:2024/webhooks/run-complete"

# Optional: Postgres (leave unset so `make dev` auto-starts postgres:16 on 127.0.0.1:5433)
# POSTGRES_URI="postgresql://postgres:postgres@127.0.0.1:5433/postgres"

# Optional: Only needed for Desktop login against localhost or testing LangSmith OAuth directly
# LANGSMITH_OAUTH_CLIENT_ID=""
# LANGSMITH_OAUTH_CLIENT_SECRET=""
# LANGSMITH_CONNECTION_URL="https://dev.smith.langchain.com"  # if targeting dev LangSmith
```

### `open-swe/mda/.env`

Every `agent`, `reviewer`, and `review-scout` run executes in `mda/`:

```bash
OPEN_SWE_BACKEND_URL="http://localhost:2024"
LANGSMITH_API_KEY=""               # must be an API key, not a `langsmith auth login` OAuth profile
LANGSMITH_GATEWAY_API_KEY=""
MDA_SERVICE_SECRET=""              # match open-swe/.env if testing GitHub/Linear/Slack channels
```

Unset `ANTHROPIC_BASE_URL` in the shell running `make dev-mda` if another tool sets it.

### Start the backend stack

From `open-swe/`, run each command in its own terminal:

1. **Tunnel** (exposes only `/webhooks/*` and sandbox proxy/tool callbacks via `examples/ngrok/webhooks-only.yml`):

   ```bash
   make tunnel NGROK_DOMAIN=<name>.ngrok-free.dev
   ```

1. **Backend + Postgres** (`http://localhost:2024`):

   ```bash
   make dev
   ```

1. **Managed Deep Agents runtime** (`http://localhost:2025`):

   ```bash
   make dev-mda
   ```

## 3. Web development setup (recommended)

Robin's web UI lives in `smith-frontend/src/Pages/Robin/` (`open-swe/ui/` is only the redirect and backend-proxy shell).
Web development does **not** require a LangSmith OAuth app.

### Option A: `smith-frontend` against your local Robin backend

`DashboardAuthentication.langsmith_claims()` (`openswe/dashboard/authentication.py`) authenticates requests from `smith-frontend` using your existing LangSmith session credential (`Authorization: Bearer ...` / `X-Api-Key`), verifying it against `GET <LANGSMITH_ENDPOINT>/auth` and signing you in automatically.

1. Make sure `LANGSMITH_ENDPOINT` (and your LangSmith workspace) in `open-swe/.env` matches the LangSmith environment `smith-frontend` is targeting (for example, `LANGSMITH_ENDPOINT="https://dev.api.smith.langchain.com"` when using `remote-dev`).
1. Start the local backend stack from step 2 (`make tunnel`, `make dev`, `make dev-mda`).
1. From `smith-frontend/`, start Vite with Robin enabled and pointed at your local backend:

   ```bash
   VITE_ROBIN_ENABLED=true DASHBOARD_API_URL=http://localhost:2024 pnpm start:remote-dev
   ```

1. Sign in to LangSmith in your browser and navigate to `/o/<org-id>/robin`.

### Option B: Frontend-only iteration against a deployed backend

If you are only working on UI changes in `smith-frontend/src/Pages/Robin/` and do not need a local Robin backend or MDA runtime, point `smith-frontend` at a deployed dev or staging Robin backend instead:

```bash
cd smith-frontend
VITE_ROBIN_ENABLED=true DASHBOARD_API_URL=https://<dev-robin-backend> pnpm start:remote-dev
```

### Option C: Direct local backend login via `gh` CLI (no LangSmith OAuth or GitHub App)

When `LANGSMITH_OAUTH_CLIENT_ID` and `LANGSMITH_OAUTH_CLIENT_SECRET` are unset under `langgraph dev`, `/dashboard/api/auth/login` automatically redirects to `/dashboard/api/auth/dev-login` (`openswe/dashboard/auth_routes.py`), which mints a session cookie from your logged-in `gh` CLI account.

1. Confirm `gh auth status` is logged in and set `ALLOWED_GITHUB_USERS` in `open-swe/.env` to your GitHub login.
1. Start the backend stack (`make dev`, `make dev-mda`, and `make tunnel` if running agents).
1. Visit `http://localhost:2024/dashboard/api/auth/login` (or `/dashboard/api/auth/dev-login`) to get a local session cookie.

If you need the legacy `open-swe/ui/` shell alongside the backend and MDA in one terminal, run `make dev-ui` (do not also start `make dev-mda` separately).

## 4. Desktop app development setup

The Electron app in `open-swe/desktop/` bundles the Robin UI built from `smith-frontend` (`pnpm --dir ../smith-frontend run build:robin-desktop`).

### Why Desktop against localhost requires a LangSmith OAuth app

- `desktop/src/config.cts` always opens `/dashboard/api/auth/login?desktop=true&desktop_handoff=...&desktop_port=...`.
- `auth_login` (`openswe/dashboard/auth_routes.py`) skips the `gh` `dev-login` fallback whenever `desktop=true`, and `/auth/dev-login` does not issue a `desktop_handoff` code.
- `/dashboard/api/auth/desktop/langsmith-access` requires a `langsmith` session with a stored `LangSmithLogin` OAuth grant.

### Option A: Local Desktop app against a deployed backend (no OAuth app needed)

If you are iterating on the Electron shell (`open-swe/desktop/`) or desktop UI (`smith-frontend/src/Pages/Robin/`) and cannot create a LangSmith OAuth app, run the local desktop app against a deployed dev or staging backend that already has LangSmith OAuth configured:

```bash
cd open-swe
OPEN_SWE_BACKEND_URL=https://<dev-or-staging-backend> make desktop
```

Sign-in uses the deployed backend's existing LangSmith OAuth app and completes via the PKCE loopback callback (`http://127.0.0.1:<port>/callback`).

### Option B: Local Desktop app against a local backend (requires a LangSmith OAuth app)

1. Create a LangSmith OAuth app with the redirect URI:

   ```text
   http://localhost:2024/dashboard/api/auth/langsmith/callback
   ```

1. Add the OAuth credentials to `open-swe/.env`:

   ```bash
   LANGSMITH_OAUTH_CLIENT_ID="<your-client-id>"
   LANGSMITH_OAUTH_CLIENT_SECRET="<your-client-secret>"
   # Set if your OAuth app lives in dev/staging LangSmith instead of prod:
   # LANGSMITH_CONNECTION_URL="https://dev.smith.langchain.com"
   ```

1. Start the local backend stack from step 2 (`make tunnel`, `make dev`, `make dev-mda`).
1. In another terminal from `open-swe/`, build the desktop UI bundle and launch Electron against `http://localhost:2024`:

   ```bash
   make desktop
   ```

## 5. Verify your setup

- **Backend health:** `curl http://localhost:2024/ok`
- **Tunnel policy:** `curl https://<name>.ngrok-free.dev/webhooks/slack` should return `{"status":"ok", ...}`, while `curl https://<name>.ngrok-free.dev/ok` should return ngrok's `404` (confirming only allowed webhook/callback routes are exposed).

Start local runs from the Robin UI connected to your local backend or from Slack using a bot configured for your local tunnel.
GitHub mentions cannot start local runs: GitHub sends them to the deployed MDA's GitHub channel, which calls `/mda/channel-api/*`.
The local tunnel does not forward that path.

## Further reading

- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) — full backend reference, GitHub/Slack app setup, worktree state, and troubleshooting
- [`mda/README.md`](mda/README.md) — Managed Deep Agents runtime architecture and environment variables
- [`.claude/skills/local-gh-dev/SKILL.md`](.claude/skills/local-gh-dev/SKILL.md) — using `gh` CLI `dev-login` and running local reviewer/agent turns
