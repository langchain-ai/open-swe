"""Shared environment + constants for the full-flow E2E.

Imported FIRST by both the agent graph entrypoint and the HTTP harness, before
any ``agent.*`` module — several webapp/auth/slack constants are read into module
globals at import time, so the env must be set beforehand.

Everything here only configures *boundaries* (where the stand-in sandboxes live,
which fake API URLs, where git writes its global config). The agent code itself is unchanged.
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TMP = Path(os.environ.setdefault("E2E_TMP", str(Path(__file__).parent / ".e2e-tmp")))

# Demo repo the fake GitHub serves and the agent operates on.
OWNER = "fakeorg"
REPO = "demo"
BASE_BRANCH = "main"
FEATURE_BRANCH = "add-greet"
PR_TITLE = "Add greet() helper"
FEATURE_FILE = "greet.py"
SECOND_OWNER = "anotherorg"
SECOND_REPO = "companion"
SECOND_FEATURE_BRANCH = "add-integration"
SECOND_PR_TITLE = "Add companion integration"

# Fixed Slack identifiers so the mock UI and assertions are deterministic.
BOT_USER_ID = "U0BOT"
BOT_USERNAME = "open-swe"
DEMO_CHANNEL = "CDEMO01"
# Shaped like a real channel id, so a repository's `reviewChannel` resolves without a name search.
REVIEW_CHANNEL = "CREVIEWS01"
HUMAN_USER = "U_HUMAN"
# A Slack account with no Open SWE side: never signed in, never linked.
UNLINKED_USER = "U_CAROL"

PORT = os.environ.setdefault("E2E_PORT", "2024")
BASE_URL = os.environ.setdefault("E2E_BASE", f"http://127.0.0.1:{PORT}")
# The Managed Deep Agents server (mda-dev.sh) every Open SWE thread runs on.
MDA_PORT = os.environ.setdefault("E2E_MDA_PORT", "2025")

# Where a browser reaches the dashboard: the app's own server, not this harness.
# It is a separate origin from the backend here only because the two run as
# separate processes; the browser sees the single origin a deployment gives it.
APP_URL = os.environ.get("E2E_UI_SERVER", "http://127.0.0.1:3100").rstrip("/")

_GH_DIR = TMP / "github"
_WORK_DIR = TMP / "work"
BARE_REMOTE = _GH_DIR / f"{OWNER}__{REPO}.git"
SECOND_BARE_REMOTE = _GH_DIR / f"{SECOND_OWNER}__{SECOND_REPO}.git"

_DEFAULTS = {
    # Sandboxes: the stand-in for LangSmith's sandbox service (sandbox_service.py)
    # roots every sandbox MDA or the backend opens in this throwaway temp dir.
    "E2E_SANDBOX_ROOT": str(_WORK_DIR),
    # Sandbox scripts write themselves and their logs here. The default,
    # /open-swe/environment, assumes a sandbox where the agent is root; the
    # stand-in runs on the developer's own machine, whose root is not writable.
    "OPENSWE_SCRIPT_ROOT": str(TMP / "open-swe" / "environment"),
    # Keep git's --global writes (bot identity) out of the user's ~/.gitconfig.
    "GIT_CONFIG_GLOBAL": str(TMP / "gitconfig-global"),
    "GIT_CONFIG_SYSTEM": "/dev/null",
    # Path the scripted agent clones from (a local bare repo = "fake GitHub").
    "E2E_REMOTE": str(BARE_REMOTE),
    "E2E_SECOND_REMOTE": str(SECOND_BARE_REMOTE),
    # Pull requests, repositories and users live in PostgreSQL, and the server
    # refuses to start without it. CI provides a service on this URI; locally
    # any PostgreSQL on 5432 works. Export POSTGRES_URI to point elsewhere.
    "POSTGRES_URI": "postgresql://postgres:postgres@localhost:5432/postgres",
    # Webhook signing + bot identity.
    # MDA's channels sign their calls to the backend with it: a Standard Webhooks
    # secret, the only shape MDA takes.
    "MDA_SERVICE_SECRET": "whsec_cm9iaW4tZTJlLW1kYS1zZXJ2aWNlLXNlY3JldC0zMmI=",
    "SLACK_SIGNING_SECRET": "test-slack-secret",
    "RUN_COMPLETE_WEBHOOK_SECRET": "test-run-complete-secret",
    "SLACK_BOT_TOKEN": "xoxb-test-token",
    "SLACK_APP_ID": "A_TEST",
    "SLACK_BOT_USER_ID": BOT_USER_ID,
    "SLACK_BOT_USERNAME": BOT_USERNAME,
    "SLACK_TEAM_ID": "T_TEST",
    # Slack runs resolve the repo from this when the channel/thread carry none.
    "DEFAULT_REPO_OWNER": OWNER,
    "DEFAULT_REPO_NAME": REPO,
    # Bot-token-only mode: lets Slack runs proceed without a per-user OAuth token.
    # Tracing and the platform metadata loop stay off: the key is not real.
    "LANGSMITH_API_KEY": "test-bot-mode",
    "LANGSMITH_TRACING": "false",
    "LANGSMITH_CONTROL_PLANE_API_KEY": "",
    # SDK client target (same dev server).
    "LANGGRAPH_URL": BASE_URL,
    "MDA_RUNTIME_URL": f"http://127.0.0.1:{MDA_PORT}",
    "REMOTE_RUNTIME_TOKEN_SECRET": "test-remote-runtime-token-secret",
    # Dashboard: the "Open in Web" link target + session-cookie signing.
    # The link points at the app server, so following it lands the browser on
    # the origin a real user is on rather than on the backend.
    "DASHBOARD_BASE_URL": APP_URL,
    "DASHBOARD_API_BASE_URL": BASE_URL,
    "DASHBOARD_ALLOWED_ORIGINS": f"{APP_URL},{BASE_URL},robin://app",
    # At least 32 bytes: a shorter key makes PyJWT warn on every session decode
    # from a worker thread, which holds the warnings lock while logging. The dev
    # log renderer warns from inside its handler, so the two lock orders cross
    # and deadlock the backend's event loop for the rest of the shard.
    "DASHBOARD_JWT_SECRET": "test-dashboard-jwt-secret-for-e2e-sessions",
    # The scripted model calls tools directly, which the code arm of the split refuses.
    "TOOL_MODE_EXPERIMENT": "false",
}

# Named test users (the Slack sender dropdown + the dashboard login picker, and
# the identities the automated tests log in as). Each maps a Slack sender id to
# a dashboard login with a matching email, so the Slack thread's owner (resolved
# by email) is the same person when they sign in. The first (Alice) is the
# default Slack sender, hence the default thread owner.
# ``github_id`` is the immutable numeric id GitHub keys an account on, which is
# what a ``user_identity`` row stores; the login is only a display handle.
TEST_USERS = [
    {
        "name": "Alice",
        "slack_id": "U_ALICE",
        "login": "alice",
        "email": "alice@example.com",
        "github_id": "1001",
    },
    {
        "name": "Bob",
        "slack_id": "U_BOB",
        "login": "bob",
        "email": "bob@example.com",
        "github_id": "1002",
    },
    {
        "name": "Dana",
        "slack_id": "U_DANA",
        "login": "dana",
        "email": "dana@example.com",
        "github_id": "1005",
    },
]

# Alice is the instance admin (so admin threads + the Defaults dashboard are
# reachable); Bob is a plain member, which is what the deny-side assertions use.
ADMIN_USER = TEST_USERS[0]
_DEFAULTS["ALLOWED_GITHUB_USERS"] = ",".join(
    [
        *(user["login"] for user in TEST_USERS),
        "carol",
        "octocat",
        "thread-tools-e2e",
        "threads-workspace-e2e",
        "workspace-default-onboarding-e2e",
    ]
)
# LangSmith sign-ins are admin only by GitHub login (session_is_admin drops their email).
_DEFAULTS["CONFIGURED_ADMINS"] = f"{ADMIN_USER['login']},{ADMIN_USER['email']}"

# The default Slack sender / thread owner; a session with this email may continue
# the thread on the web. Any other logged-in user is read-only.
SAME_USER = {"login": TEST_USERS[0]["login"], "email": TEST_USERS[0]["email"]}
OTHER_USER = {"login": TEST_USERS[1]["login"], "email": TEST_USERS[1]["email"]}

for _k, _v in _DEFAULTS.items():
    os.environ.setdefault(_k, _v)

for _d in (TMP, _GH_DIR, _WORK_DIR):
    _d.mkdir(parents=True, exist_ok=True)

FAKE_GITHUB_API = f"{BASE_URL}/fake-gh"
FAKE_SLACK_API = f"{BASE_URL}/fake-slack"
