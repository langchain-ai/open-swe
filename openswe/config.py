"""Every environment variable Open SWE reads, declared once.

Read values lazily through ``ENV.<NAME>`` so late secret hydration, rotated keys
and test monkeypatching are all observed. An empty value counts as unset.
Deprecated names are honored only here, as ``aliases`` of the current name or as
entries flagged ``deprecated`` for the startup report; nothing else in the
codebase reads ``os.environ`` for configuration.
"""

import os
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class EnvVar:
    name: str
    description: str
    default: str | None = None
    aliases: tuple[str, ...] = ()
    secret: bool = False
    deprecated: str | None = None
    # Current variable that makes this deprecated one redundant. When both are set
    # (LangGraph Platform injects the legacy LANGCHAIN_* names next to the
    # LANGSMITH_* ones) the deprecated one is not worth a warning.
    replaced_by: str | None = None

    def _lookup(self, environ: Mapping[str, str] | None = None) -> tuple[str, str] | None:
        env = os.environ if environ is None else environ
        for candidate in (self.name, *self.aliases):
            value = env.get(candidate, "").strip()
            if value:
                return candidate, value
        return None

    def source(self, environ: Mapping[str, str] | None = None) -> str | None:
        """The variable name that supplied the value, or None when unset."""
        found = self._lookup(environ)
        return found[0] if found else None

    def is_set(self, environ: Mapping[str, str] | None = None) -> bool:
        return self._lookup(environ) is not None

    def optional(self, environ: Mapping[str, str] | None = None) -> str | None:
        """The configured value, ignoring the declared default."""
        found = self._lookup(environ)
        return found[1] if found else None

    def get(self, default: str | None = None, environ: Mapping[str, str] | None = None) -> str:
        """The configured value, else ``default``, else the declared default, else ``""``."""
        value = self.optional(environ)
        if value is not None:
            return value
        if default is not None:
            return default
        return self.default or ""

    def require(self, environ: Mapping[str, str] | None = None) -> str:
        value = self.optional(environ)
        if value is None:
            raise KeyError(self.name)
        return value

    def get_int(self, default: int, environ: Mapping[str, str] | None = None) -> int:
        raw = self.optional(environ)
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"{self.name} must be an integer, got {raw!r}") from exc

    def get_bool(self, default: bool = False, environ: Mapping[str, str] | None = None) -> bool:
        raw = self.optional(environ)
        if raw is None:
            return default
        lowered = raw.lower()
        if lowered in _TRUTHY:
            return True
        if lowered in _FALSY:
            return False
        return default

    def get_list(self, environ: Mapping[str, str] | None = None) -> list[str]:
        """Comma-separated values, trimmed, empties dropped."""
        return [item.strip() for item in self.get(environ=environ).split(",") if item.strip()]


class Registry:
    def __init__(self) -> None:
        self._vars: dict[str, EnvVar] = {}

    def var(
        self,
        name: str,
        description: str,
        *,
        default: str | None = None,
        aliases: tuple[str, ...] = (),
        secret: bool = False,
        deprecated: str | None = None,
        replaced_by: str | None = None,
        validate: Callable[[EnvVar], bool] | None = None,
    ) -> EnvVar:
        if name in self._vars:
            raise ValueError(f"{name} declared twice")
        var = EnvVar(name, description, default, aliases, secret, deprecated, replaced_by)
        if validate is not None and not validate(var):
            raise ValueError(f"Invalid {name}. {description}")
        self._vars[name] = var
        return var

    def __getattr__(self, name: str) -> EnvVar:
        try:
            return self.__dict__["_vars"][name]
        except KeyError:
            raise AttributeError(f"undeclared environment variable {name}") from None

    def __getitem__(self, name: str) -> EnvVar:
        try:
            return self._vars[name]
        except KeyError:
            raise KeyError(f"undeclared environment variable {name}") from None

    def __contains__(self, name: object) -> bool:
        return name in self._vars

    def variables(self) -> Iterator[EnvVar]:
        return iter(self._vars.values())


ENV = Registry()

ENV.var(
    "ROBIN_TRACE_PROJECT_GROUPS",
    "Comma-separated project-name:LangSmith-user-group-id pairs; first matching group wins. "
    "Use pre-created, access-restricted projects in Robin's tracing workspace, and deploy "
    "an MDA runtime that routes its runs' traces before enabling this.",
    validate=lambda var: all(
        re.fullmatch(r"[^\s,]+:[^:\s,]+", pair) is not None for pair in var.get_list()
    ),
)

# --- LangSmith and LangGraph -------------------------------------------------------
ENV.var(
    "LANGSMITH_API_KEY",
    "LangSmith API key for sandboxes, trace links and feedback; the LangSmith SDK "
    "reads the same variable for tracing and LangGraph Platform injects it.",
    secret=True,
)
ENV.var(
    "LANGSMITH_ENDPOINT",
    "LangSmith API endpoint; set for self-hosted or regional LangSmith.",
    default="https://api.smith.langchain.com",
)
ENV.var(
    "LANGSMITH_WORKSPACE_ID",
    "LangSmith workspace used by Robin's skills Hub; defaults to LANGSMITH_TENANT_ID.",
)
ENV.var(
    "LANGSMITH_TENANT_ID",
    "LangSmith workspace id used in trace links; discovered from the workspace when unset.",
)
ENV.var(
    "LANGSMITH_PROJECT",
    "LangSmith project every run traces into and trace links point at; the SDK reads it and "
    "LangGraph Platform sets it to the deployment name.",
    default="default",
    aliases=("LANGCHAIN_PROJECT",),
)
ENV.var(
    "LANGSMITH_GATEWAY_API_KEY",
    "LangSmith key with gateway:invoke for the LLM Gateway.",
    secret=True,
)
ENV.var(
    "LANGSMITH_GATEWAY_BASE_URL",
    "LangSmith LLM Gateway host.",
    default="https://gateway.smith.langchain.com",
)
ENV.var(
    "GATEWAY_SPEND_POLICY_ID",
    "Gateway spend-cap policy on Robin's own gateway key, sampled every few minutes so a "
    "monitor can warn before it blocks. Unset: nothing is sampled.",
)
ENV.var(
    "REVIEWER_OUTCOMES_DATASET",
    "LangSmith dataset for reviewer finding outcomes.",
    default="openswe-reviewer-outcomes",
)
ENV.var(
    "LANGGRAPH_URL",
    "URL of the LangGraph server the FastAPI side calls to create and stream runs.",
    default="http://localhost:2024",
)
ENV.var(
    "MDA_RUNTIME_URL",
    "Managed Deep Agents deployment (mda/) that runs the agent and reviewer graphs; "
    "required, the backend refuses to start without it.",
)
ENV.var(
    "MDA_RUNTIME_API_KEY",
    "LangSmith key the backend uses to call MDA_RUNTIME_URL; defaults to LANGSMITH_API_KEY.",
    secret=True,
)
ENV.var(
    "MDA_POORWILL_RUNTIME_URL",
    "A second deployment of the same MDA app (mda/), a sandbox deployment on poorwill, in "
    "the same workspace and with the same MDA_SERVICE_SECRET. Set: a person who turns on "
    "poorwill_runtime in their dashboard preferences gets their new dashboard threads "
    "there, and each such thread stays on it; every other thread stays on MDA_RUNTIME_URL.",
)
ENV.var(
    "MDA_POORWILL_RUNTIME_API_KEY",
    "LangSmith key the backend uses to call MDA_POORWILL_RUNTIME_URL; defaults to "
    "MDA_RUNTIME_API_KEY, then LANGSMITH_API_KEY.",
    secret=True,
)
ENV.var(
    "MDA_WORKSPACE_ID",
    "LangSmith workspace of the deployment at MDA_RUNTIME_URL (its LANGSMITH_WORKSPACE_ID, or "
    "else its LANGSMITH_TENANT_ID), which its channels resolve people's Agent Auth principals "
    "in; defaults to this backend's own workspace.",
)
ENV.var(
    "ROBIN_SKILLS_HUB_PREFIX",
    "Context Hub skill repository prefix in the LangSmith workspace (lowercase letters, numbers "
    "and hyphens, up to 40 characters): organization skills live in `-/<name>` and each "
    "person's in `-/<name>-user-<users.id>`. Defaults to `robin-skills` in production and "
    "`robin-skills-<OPENSWE_ENV>` elsewhere, since Robin's environments share a workspace; "
    "the backend names the repositories to its MDA runtime each run. "
    "Repositories are private to the LangSmith workspace, not each person.",
)
ENV.var(
    "ROBIN_ORG_SKILLS_HUB_PREFIX",
    "Overrides the Context Hub repository prefix for organization skills only; defaults to "
    "the prefix resolved from ROBIN_SKILLS_HUB_PREFIX and OPENSWE_ENV. Robin treats an "
    "overridden organization skills repository as read-only outside production.",
)
ENV.var(
    "ROBIN_MEMORY_HUB_REPO",
    "Context Hub repository of the deployment at MDA_RUNTIME_URL, which keeps Robin's shared "
    "memory under memories/agent/ (the deployment's name, such as open-swe-mda-prod), in "
    "MDA_WORKSPACE_ID, read and written with MDA_RUNTIME_API_KEY. Unset: memory maintenance "
    "does nothing.",
)
ENV.var(
    "ROBIN_MEMORY_MAINTENANCE",
    "What the daily memory maintenance job does with Robin's shared /memories/agent/ files "
    "in ROBIN_MEMORY_HUB_REPO: `off` (the default) nothing, `propose` reports validated changes "
    "without saving, `edit` commits them.",
)
ENV.var(
    "MDA_DEPLOYMENT_ID",
    "LangSmith deployment id of the deployment at MDA_RUNTIME_URL (its "
    "LANGSMITH_HOST_PROJECT_ID, shown as Deployment ID in the Deploy MDA workflow summary). "
    "Set: the backend reads the Slack bot token MDA's Slack channel keeps in Agent Auth "
    "(mda/slack-bot-token) in "
    "MDA_WORKSPACE_ID, with MDA_RUNTIME_API_KEY. Unset: it reads SLACK_BOT_TOKEN.",
)
ENV.var(
    "OPEN_SWE_SLACK_TRANSPORT",
    "How the Slack app's events reach the MDA deployment at MDA_DEPLOYMENT_ID, as its own "
    "OPEN_SWE_SLACK_TRANSPORT says: trigger_server (the default), where the Slack channel keeps "
    "the bot token as mda/slack-bot-token, or channel_service, where Agent Auth keeps it on the "
    "deployment's Slack app installation, which only the deployment reads, and the backend "
    "reads SLACK_BOT_TOKEN.",
    validate=lambda var: var.get("trigger_server") in {"trigger_server", "channel_service"},
)
ENV.var(
    "MDA_LANGSMITH_PROJECT",
    "LangSmith project the deployment at MDA_RUNTIME_URL traces its runs into (its "
    "LANGSMITH_PROJECT, which LangGraph Platform sets to the deployment name); trace links, "
    "costs, feedback and reviewer evals read runs there. Defaults to LANGSMITH_PROJECT.",
)
ENV.var(
    "MDA_SERVICE_SECRET",
    "Secret shared with the MDA deployment at MDA_RUNTIME_URL (its MDA_SERVICE_SECRET): MDA "
    "signs each call its channels make to /mda/channel-api/* with it "
    "(Standard Webhooks), and the backend verifies the signature; required for the Linear "
    "and GitHub channels.",
    secret=True,
)
ENV.var(
    "MDA_BIND_SANDBOX_AFTER_PREPARE",
    "Whether a run on MDA may prepare, and make its first model call, while its sandbox is "
    "still being opened, bound to its thread and given its proxy config; its first tool call "
    "waits for those. Defaults to true; false has every run open its sandbox before it prepares.",
    default="true",
)
ENV.var(
    "MDA_TENANT_SCOPED_THREADS",
    "Whether the backend creates its new threads on MDA scoped to the caller's workspace, or "
    "Robin's sign-in workspace when no caller names one, through MDA's trusted-backend "
    "ingress (MDA_SERVICE_SECRET), so their runs act as the person who sent them. The thread "
    "index records each thread's tenant. Needs an MDA deployment that accepts "
    "`x-mda-tenant-id`. Threads already scoped stay scoped when it is off; off by default.",
)
ENV.var(
    "TOOL_MODE_EXPERIMENT",
    "Whether new human-started agent threads split 50/50 between the default tool interface "
    "and calling every tool directly, with no `eval`, tagged `tool_mode` on their traces. "
    "Defaults to true; false leaves new threads on the default tool interface. Threads already "
    "split keep theirs.",
    default="true",
)
ENV.var(
    "MDA_GITHUB_USER_CONNECTION",
    "Slug of the MDA deployment's user GitHub OAuth connection, e.g. open-swe-github-prod: "
    "open_pull_request opens the requester's own PR with their grant there, which MDA asks "
    "them for when they have none. Unset: their dashboard GitHub sign-in.",
)
ENV.var(
    "REMOTE_RUNTIME_TOKEN_SECRET",
    "HMAC key(s) signing the run tokens MDA runs present to the agent API (/agent-api); "
    "comma-separated, the first signs and every one verifies. Required.",
    secret=True,
)
ENV.var(
    "LANGCHAIN_REVISION_ID", "Revision id LangGraph Platform injects; attached to run metadata."
)
ENV.var(
    "LANGSMITH_LANGGRAPH_GIT_REF_SHA",
    "Resolved source commit injected by LangSmith for Git-backed deployments.",
)
ENV.var(
    "OPEN_SWE_BUILD_INFO_DIR",
    "Directory of the backend's build-identity sidecar; image builds stamp /opt/open-swe-backend.",
)
ENV.var(
    "LANGSMITH_TRACING",
    "Enables LangSmith tracing; read by the LangSmith SDK and injected by LangGraph Platform.",
)
ENV.var(
    "LANGCHAIN_API_KEY",
    "Legacy SDK alias; LangGraph Platform injects the deployment's own key here, which "
    "ROBIN_AGENT_AUTH_API_KEY defaults to.",
    deprecated="Robin reads LANGSMITH_API_KEY for the SDK; only ROBIN_AGENT_AUTH_API_KEY "
    "falls back to this legacy alias.",
    replaced_by="LANGSMITH_API_KEY",
)
ENV.var(
    "LANGCHAIN_TRACING_V2",
    "Legacy SDK alias.",
    deprecated="set LANGSMITH_TRACING=true instead; this legacy alias is ignored by Robin.",
    replaced_by="LANGSMITH_TRACING",
)
# --- GitHub ------------------------------------------------------------------------------
ENV.var("GITHUB_APP_ID", "Numeric GitHub App id used as the JWT issuer.")
ENV.var("GITHUB_APP_CLIENT_ID", "GitHub App client id for the dashboard OAuth flow.")
ENV.var(
    "GITHUB_APP_CLIENT_SECRET",
    "GitHub App client secret for the dashboard OAuth flow.",
    secret=True,
)
ENV.var(
    "GITHUB_APP_PRIVATE_KEY", "GitHub App private key (PEM) used to sign app JWTs.", secret=True
)
ENV.var("GITHUB_APP_INSTALLATION_ID", "GitHub App installation used when a run names none.")
ENV.var(
    "DISABLE_ROBIN_APPROVES",
    "Disable publishing Robin Approves checks and notes in non-production deployments.",
    default="false",
)
ENV.var(
    "MERGE_QUEUE_DISPATCH_SECRET",
    "Backend-only signing secret for the queue dispatch gateway; never used by agents.",
    secret=True,
)
ENV.var("OPEN_SWE_MENTION_TAGS", "Comma-separated handles this deployment answers to.")
ENV.var("EXTRA_INTERNAL_BOT_LOGINS", "Comma-separated bot logins treated as internal commenters.")
ENV.var(
    "ALLOWED_GITHUB_ORGS", "Comma-separated GitHub orgs allowed for webhooks and dashboard login."
)
ENV.var("ALLOWED_GITHUB_USERS", "Comma-separated GitHub users allowed to log in to the dashboard.")
ENV.var("ALLOWED_GITHUB_REPOS", "Comma-separated owner/repo pairs allowed for webhooks.")
ENV.var("PUBLIC_REPO_ORG_GATE", "Single org whose members may trigger runs on public repos.")
ENV.var(
    "DEFAULT_REPO_OWNER",
    "Default GitHub owner when a run names no repository.",
    default="langchain-ai",
)
ENV.var("DEFAULT_REPO_NAME", "Default GitHub repository when a run names none.")
ENV.var("SLACK_REPO_OWNER", "Slack-specific default repository owner.")
ENV.var("SLACK_REPO_NAME", "Slack-specific default repository name.")

# --- Slack and Linear ----------------------------------------------------------------------
ENV.var(
    "SLACK_BOT_TOKEN",
    "Slack bot user OAuth token (xoxb-...); required unless MDA_DEPLOYMENT_ID is set, which "
    "reads it from Agent Auth.",
    secret=True,
)
ENV.var(
    "SLACK_ALERTS_CHANNEL_ID",
    "Slack channel for rate-limited operational alerts; unset disables Slack delivery, not local logging.",
)
ENV.var(
    "SLACK_SIGNING_SECRET",
    "HMAC secret for Slack webhook deliveries; needed only where the Slack app's URLs point "
    "at this backend's /webhooks/slack, which rejects every request without it.",
    secret=True,
)
ENV.var("SLACK_BOT_USER_ID", "Slack user id of the bot, for mention detection.")
ENV.var("SLACK_BOT_USERNAME", "Slack handle of the bot, for readable conversation context.")
ENV.var("SLACK_CLIENT_ID", "Slack app client id for Sign in with Slack.")
ENV.var("SLACK_CLIENT_SECRET", "Slack app client secret for Sign in with Slack.", secret=True)
ENV.var("SLACK_TEAM_ID", "Restrict Sign in with Slack to one workspace.")
ENV.var(
    "SLACK_PUBLIC_BASE_URL",
    "Public URL for Slack webhooks and the Sign in with Slack callback; defaults to "
    "DASHBOARD_API_BASE_URL. Use the ngrok URL when the dashboard runs on localhost.",
)
ENV.var("SLACK_APP_ID", "Slack app id (A...) of the Robin Slack app.")

# --- Dashboard ------------------------------------------------------------------------------
ENV.var(
    "DASHBOARD_BASE_URL",
    "Public URL of the dashboard frontend; defaults to LANGGRAPH_URL when the backend serves "
    "the dashboard (bundled build or DASHBOARD_DEV_SERVER_URL).",
)
ENV.var(
    "DASHBOARD_LINK_BASE_URL",
    "Base URL of the dashboard links Robin sends (Slack, GitHub, notifications), when another "
    "frontend serves the same routes, e.g. https://smith.langchain.com/o/<workspace>/robin for "
    "Robin in LangSmith; defaults to DASHBOARD_BASE_URL, which keeps serving sign-in, CORS and "
    "the desktop app. A browser opening these links must have its origin in "
    "DASHBOARD_ALLOWED_ORIGINS.",
)
ENV.var(
    "SANDBOX_PUBLIC_BASE_URL",
    "Public HTTPS URL sandboxes reach the backend through, for its proxy callback and tool "
    "channel; defaults to DASHBOARD_API_BASE_URL. Use the ngrok URL when the backend runs on "
    "localhost.",
)
ENV.var(
    "DASHBOARD_API_BASE_URL",
    "Public URL browsers use for /dashboard/api/* and OAuth callbacks; defaults to LANGGRAPH_URL.",
)
ENV.var(
    "DASHBOARD_STATIC_DIR",
    "Directory holding the dashboard build (ui/.output/public) served at /; defaults to the "
    "in-repo build when present.",
)
ENV.var(
    "DASHBOARD_DEV_SERVER_URL",
    "Local development only: Vite dev server the backend forwards UI requests to instead of "
    "serving a build, so the dashboard hot-reloads on the backend's origin.",
)
ENV.var(
    "OPENSWE_ALTERNATIVE_ENVS",
    "Comma-separated name:url backends (e.g. preview:https://...,staging:https://...) the "
    "desktop app connected to this one offers to switch to until it restarts.",
)
ENV.var("DASHBOARD_ALLOWED_ORIGINS", "Comma-separated extra origins allowed for credentialed CORS.")
ENV.var(
    "DASHBOARD_ALIAS_URLS",
    "Comma-separated other origins whose dashboard proxy also serves this backend (e.g. a "
    "second domain). A request arriving through one gets its sign-in and MCP URLs there; "
    "each needs its OAuth callbacks registered first.",
)
ENV.var(
    "DASHBOARD_JWT_SECRET",
    "HMAC secret for dashboard session cookies and OAuth state.",
    secret=True,
)
ENV.var(
    "TOKEN_ENCRYPTION_KEY",
    "Fernet key(s) encrypting stored OAuth tokens, most recent first.",
    secret=True,
)
ENV.var("CONFIGURED_ADMINS", "Comma-separated GitHub logins or emails with admin access.")
ENV.var(
    "LANGSMITH_CONNECTION_URL",
    "LangSmith API origin people connect their own accounts to (Sign in with LangSmith).",
    default="https://api.smith.langchain.com",
)
ENV.var(
    "ROBIN_GATEWAY_AGENT_ID",
    "This deployment's LangSmith agent id, which picks a person's Robin budget out of the "
    "gateway spend caps on Robin's usage page; production's agent when OPENSWE_ENV is "
    "`production`, and no Robin budget elsewhere unless set.",
)
ENV.var(
    "LANGSMITH_OAUTH_CLIENT_ID",
    "Confidential OAuth application registered in the LangSmith organization (Settings > "
    "OAuth applications) for personal LangSmith connections. Unset hides the connection.",
)
ENV.var(
    "LANGSMITH_OAUTH_CLIENT_SECRET",
    "Client secret of the LANGSMITH_OAUTH_CLIENT_ID application. Unset hides the connection.",
    secret=True,
)
ENV.var(
    "LANGSMITH_DESKTOP_OAUTH_CLIENT_ID",
    "Public LangSmith OAuth client (PKCE, no secret, loopback redirect) the desktop app signs in "
    "to LangSmith with itself; LangSmith seeds `robin` for this in every database. Unset keeps "
    "the desktop on Robin's own session.",
)
ENV.var(
    "LMT_KIT_ID",
    "LangSmith Managed Tools kit a private thread loads as the MCP connection lmt, called with "
    "its owner's LangSmith sign-in, alongside each MCP server the owner added for themselves. "
    "Unset loads the owner's me kit, every server they can use.",
)
ENV.var(
    "LMT_BOT_KIT_ID",
    "LangSmith Managed Tools kit every other run loads as the MCP connection lmt, called as "
    "LMT_BOT_PROFILE_ID. Unset leaves managed tools out of those runs.",
)
ENV.var(
    "LMT_BOT_PROFILE_ID",
    "LangSmith Managed Tools profile whose credentials LMT_BOT_KIT_ID runs with, called with "
    "LANGSMITH_API_KEY (needs workspaces:credentials:use). Unset leaves managed tools out of "
    "runs outside private threads.",
)
ENV.var(
    "LMT_TENANT_ID",
    "Optional LangSmith workspace to pin Managed Tools to. Unset uses the workspace each "
    "person chose when connecting LangSmith.",
)
ENV.var(
    "ROBIN_AGENT_ACCESS_TOKENS",
    "Name people to LangSmith with agent access tokens Agent Auth mints for this "
    "deployment (ROBIN_AGENT_AUTH_API_KEY) instead of their stored LangSmith login. Needs a "
    "deployment LangSmith lets act for the members of Robin's workspace. Off by default.",
)
ENV.var(
    "ROBIN_AGENT_AUTH_API_KEY",
    "This deployment's own LangSmith key, which Agent Auth takes as its proof when minting "
    "agent access tokens. Defaults to the key LangGraph Platform injects as LANGCHAIN_API_KEY.",
    aliases=("LANGCHAIN_API_KEY",),
    secret=True,
)
ENV.var(
    "LANGSMITH_AGENT_ACCESS_TOKEN_GATEWAY_AUDIENCE",
    "Audience of the agent access tokens Robin sends the LLM Gateway: the gateway endpoint "
    "Agent Auth issues them for. Defaults to LANGSMITH_GATEWAY_BASE_URL.",
)
ENV.var("RUN_COMPLETE_WEBHOOK_SECRET", "Token authenticating /webhooks/run-complete.", secret=True)
ENV.var("COMPLETION_WEBHOOK_URL", "Where LangGraph posts run-completion webhooks.")

# --- Analytics -------------------------------------------------------------------------------
ENV.var(
    "POSTGRES_URI", "LangGraph deployment PostgreSQL URI available to custom code.", secret=True
)
ENV.var(
    "LANGSMITH_LANGGRAPH_API_VARIANT",
    "LangGraph API runtime variant.",
    default="",
)
ENV.var(
    "OPENSWE_ENV",
    "Agent prompt deployment environment (production, staging, preview, or local); "
    "`preview` also lets startup drop superseded migration revisions and turns off reviewer auto-assignment.",
)
ENV.var(
    "OPENSWE_SOURCE_REPO",
    "GitHub repository (owner/name) the agent changes when asked to change Open SWE itself.",
    default="langchain-ai/open-swe",
)
ENV.var(
    "OPENSWE_SOURCE_PATH",
    "Directory of OPENSWE_SOURCE_REPO that holds Open SWE, when it is not the repository root.",
)
ENV.var(
    "SEGMENT_BROWSER_WRITE_KEY",
    "Optional public Segment source write key for browser and backend capture, served to "
    "the web and desktop UI. Unset disables Segment; use a separate source per environment.",
    default="",
)
ENV.var("DD_ENV", "Shared Datadog and analytics environment.", default="production")
ENV.var("DD_RUM_APPLICATION_ID", "Public Datadog RUM application ID for the dashboard.")
ENV.var("DD_RUM_CLIENT_TOKEN", "Public Datadog RUM browser client token for the dashboard.")
ENV.var("DD_RUM_SITE", "Datadog RUM site for the dashboard.", default="us5.datadoghq.com")
ENV.var("ANALYTICS_SUMMARY_VERSION", "Active metric semantics version.", default="1")
ENV.var("ANALYTICS_PR_MATURITY_DAYS", "PR cohort maturity period.", default="14")
ENV.var("ANALYTICS_MIN_COHORT_SIZE", "Minimum aggregate cohort size.", default="5")
ENV.var(
    "POSTGRES_SLOW_QUERY_MS",
    "Log application queries and write-capable transaction scopes at or above this duration in milliseconds; 0 disables.",
    default="1000",
)
ENV.var(
    "POSTGRES_PING_AFTER_IDLE_SECONDS",
    "Ping a pooled connection as it leaves the pool only once it sat idle this many seconds; "
    "0 pings every checkout.",
    default="5",
)
ENV.var(
    "POSTGRES_SLOW_CHECKOUT_MS",
    "Log a PostgreSQL pool checkout at or above this duration in milliseconds; 0 disables.",
    default="250",
)
ENV.var("ANALYTICS_POOL_SIZE", "PostgreSQL connection pool size per process.", default="5")
ENV.var(
    "ANALYTICS_POOL_OVERFLOW", "PostgreSQL connections allowed beyond the pool size.", default="35"
)
ENV.var("ANALYTICS_POOL_TIMEOUT_SECONDS", "PostgreSQL pool checkout timeout.", default="5")
ENV.var(
    "POSTGRES_POOL_RECYCLE_SECONDS",
    "Recycle pooled PostgreSQL connections after this many seconds so backends release RSS; "
    "-1 disables.",
    default="600",
)
ENV.var(
    "POSTGRES_STATEMENT_CACHE_SIZE",
    "Prepared statements cached per asyncpg connection; 0 disables.",
    default="25",
)
ENV.var("ANALYTICS_HEALTH_TIMEOUT_SECONDS", "Analytics readiness timeout.", default="3")
ENV.var("ANALYTICS_OUTBOX_MAX_ATTEMPTS", "Delivery attempts before dead-lettering.", default="10")
ENV.var("ANALYTICS_RAW_EVENT_MONTHS", "Online raw-event retention.", default="25")
ENV.var("ANALYTICS_AGGREGATE_YEARS", "Aggregate summary retention.", default="7")
ENV.var("ANALYTICS_PERSON_MONTHS", "Named identity and summary retention.", default="13")
ENV.var("ANALYTICS_ACK_OUTBOX_DAYS", "Acknowledged outbox retention.", default="30")
ENV.var("ANALYTICS_RECEIPT_DAYS", "Ingestion-receipt retention.", default="90")

# --- Models and tools ------------------------------------------------------------------------
ENV.var("LLM_MODEL_ID", "Default model in provider:model form.")
ENV.var(
    "LLM_REASONING_EFFORT",
    "Reasoning effort for the default model (low, medium, high, max) when no global or profile setting applies.",
)
ENV.var("LLM_FALLBACK_MODEL_ID", "Fallback model in provider:model form.")
ENV.var(
    "API_STANDARDS_SKILL_HANDLE", "Hub handle of the API standards skill.", default="api-standards"
)
ENV.var("DEFAULT_PROMPT_PATH", "Path to a default prompt file.")

# --- Sandboxes ---------------------------------------------------------------------------------
ENV.var("DEFAULT_SANDBOX_SNAPSHOT_FS_CAPACITY_BYTES", "Root filesystem size for new sandboxes.")
ENV.var("DEFAULT_SANDBOX_VCPUS", "vCPUs for new sandboxes.")
ENV.var("DEFAULT_SANDBOX_MEM_BYTES", "Memory for new sandboxes.")
ENV.var("DEFAULT_SANDBOX_IDLE_TTL_SECONDS", "Idle seconds before a sandbox stops; 0 disables.")
ENV.var(
    "DEFAULT_SANDBOX_DELETE_AFTER_STOP_SECONDS", "Seconds after stop before deletion; 0 disables."
)
ENV.var("SANDBOX_EXECUTE_CLIENT_GRACE_SECONDS", "Client-side grace past a command's own timeout.")
ENV.var(
    "LANGSMITH_SANDBOX_ENDPOINT",
    "LangSmith API endpoint whose sandboxes the backend creates and opens, and whose keys it "
    "verifies sandbox proxy callbacks with; defaults to LANGSMITH_ENDPOINT. Set it, with "
    "LANGSMITH_SANDBOX_API_KEY, to run sandboxes in a hosted LangSmith while people sign in "
    "to another, such as a local one.",
)
ENV.var(
    "LANGSMITH_SANDBOX_API_KEY",
    "LangSmith API key for the sandboxes at LANGSMITH_SANDBOX_ENDPOINT; defaults to "
    "LANGSMITH_API_KEY.",
    secret=True,
)
ENV.var(
    "LANGSMITH_SANDBOX_WORKSPACE_ID",
    "LangSmith workspace for the sandboxes at LANGSMITH_SANDBOX_ENDPOINT; without it, sandbox "
    "calls go to LANGSMITH_SANDBOX_API_KEY's own workspace.",
)
ENV.var(
    "EXECUTION_SNAPSHOT_PREFIX",
    "Prefix for execution image snapshot names.",
    default="openswe",
    aliases=(
        "WORKSPACE_SNAPSHOT_PREFIX",
        "ENVIRONMENT_SNAPSHOT_PREFIX",
    ),
)
ENV.var(
    "OPENSWE_SCRIPT_ROOT",
    "Where setup/update scripts and their logs live inside a sandbox. "
    "The default assumes a sandbox where the agent is root; the E2E's stand-in sandboxes "
    "run on a developer's own machine, whose filesystem root is not writable.",
    default="/open-swe/environment",
)
ENV.var(
    "EXECUTION_REFRESH_TIMEOUT_SECONDS",
    "Deadline for the setup script on a builder sandbox.",
    aliases=(
        "WORKSPACE_REFRESH_TIMEOUT_SECONDS",
        "ENVIRONMENT_REFRESH_TIMEOUT_SECONDS",
    ),
)
ENV.var(
    "EXECUTION_UPDATE_TIMEOUT_SECONDS",
    "Deadline for the update script on a builder sandbox.",
    aliases=(
        "WORKSPACE_UPDATE_TIMEOUT_SECONDS",
        "ENVIRONMENT_UPDATE_TIMEOUT_SECONDS",
    ),
)
ENV.var(
    "EXECUTION_CAPTURE_TIMEOUT_SECONDS",
    "Deadline for capturing a builder sandbox as an execution image.",
    aliases=(
        "WORKSPACE_CAPTURE_TIMEOUT_SECONDS",
        "ENVIRONMENT_CAPTURE_TIMEOUT_SECONDS",
    ),
)

# --- Object storage ----------------------------------------------------------------------------
ENV.var(
    "OBJECT_STORE_URL",
    "Endpoint of the object storage that keeps large files, such as app attachments: "
    "https://storage.googleapis.com for GCS (its XML API, with an HMAC key), or an S3, R2 or "
    "MinIO endpoint. Unset, PostgreSQL keeps every file.",
)
ENV.var("OBJECT_STORE_BUCKET", "Bucket the object storage keeps those files in.")
ENV.var(
    "OBJECT_STORE_REGION",
    "Region requests to the object storage are signed for: the bucket's region on S3; GCS takes "
    "auto, the default.",
    default="auto",
)
ENV.var(
    "OBJECT_STORE_ACCESS_KEY_ID",
    "Access key for the object storage; on GCS, the access ID of a service account's HMAC key.",
)
ENV.var(
    "OBJECT_STORE_SECRET_ACCESS_KEY",
    "Secret of OBJECT_STORE_ACCESS_KEY_ID.",
    secret=True,
)

# --- Debugging -------------------------------------------------------
ENV.var("BG_JOB_ISOLATED_LOOPS", "LangGraph background-job event-loop isolation flag.")
ENV.var(
    "EVENT_LOOP_STALL_MS",
    "Log the stack whenever the event loop goes unresponsive this many milliseconds; 0 disables.",
    default="500",
)
ENV.var(
    "GC_PAUSE_LOG_MS",
    "Log every garbage collection that holds the process this many milliseconds; 0 disables.",
    default="200",
)
ENV.var(
    "PROCESS_STATS_INTERVAL_SECONDS",
    "Log the process's threads, tasks and memory every this many seconds; 0 disables.",
    default="60",
)
ENV.var(
    "GC_FULL_COLLECTION_EVERY",
    "Middle-generation collections between full garbage collections (Python's own is 10); "
    "0 keeps Python's.",
    default="100",
)
ENV.var(
    "GC_REFREEZE_AFTER_FULL_COLLECTION",
    "Freeze what each full garbage collection leaves alive, so the next walks only what was "
    "made since; cycles that die after being frozen are never freed.",
    default="false",
)
ENV.var("DEBUG_TRACEMALLOC", "Start tracemalloc to attribute unclosed-session warnings.")
ENV.var("DEBUG_TRACEMALLOC_FRAMES", "Frames tracemalloc records per allocation.", default="25")
