# MDA connections setup

The credentials this deployment reads from [MDA connections](https://docs.langchain.com/langsmith/managed-deep-agents-connections) (LangSmith Agent Auth), and how to create them.
Run every step once for each environment: `staging` (robin-staging), `preview` (robin-dev) and `prod`.
Each backend setting is off until set, and unset keeps that credential on the backend, as before.

| Slug | Owner | Read by | Backend setting |
|---|---|---|---|
| none: a person's Agent Auth principal | user | The backend's runs for a person on a channel's thread | `MDA_WORKSPACE_ID`, when not the backend's workspace |
| `mda/github-token`, or the GitHub App's installation tokens | agent | The GitHub channel, with `github.installation_token()` | none |
| `open-swe-github-<env>` | user | `open_pull_request`, for the requester's own PR | `MDA_GITHUB_USER_CONNECTION=open-swe-github-<env>` |
| `mda/linear-token`, or the Linear app's installation token | agent | The Linear channel and automations, with `linear.installation_token()` | none |
| `mda/slack-bot-token` | agent | The backend's own Slack calls, with the Slack app's bot token; the Slack channel's `langsmith mda deploy` keeps it | `MDA_DEPLOYMENT_ID`, this deployment's id |

On the Channel Service the backend reads `SLACK_BOT_TOKEN` instead of `mda/slack-bot-token` ([README](README.md#trigger-server-or-the-channel-service)).

## 0. Prepare the shell

From the repository root, with the environment's deploy key and LangSmith workspace in the shell or `mda/.env` (never print them).
The commands below run `langsmith mda`, with the `langsmith` CLI built from this checkout (`../scripts/langsmith-mda`, which needs Go):

```bash
export ENV=prod DEPLOYMENT=open-swe-mda-prod
test -n "$LANGSMITH_API_KEY" && test -n "$LANGSMITH_WORKSPACE_ID" && echo ready
```

Find the deployment's id (the "Deploy MDA" workflow summary also shows it as `Deployment ID`):

```bash
export DEPLOYMENT_ID=$(curl -fsS "https://api.host.langchain.com/v2/deployments?name_contains=$DEPLOYMENT" \
  -H "X-Api-Key: $LANGSMITH_API_KEY" -H "X-Tenant-Id: $LANGSMITH_WORKSPACE_ID" \
  | jq -r --arg n "$DEPLOYMENT" '.resources[] | select(.name == $n) | .id')
test -n "$DEPLOYMENT_ID" && echo "$DEPLOYMENT_ID"
```

An agent-owned credential belongs to one deployment, so each agent-owned `create` below passes `--deployment-id`.
Without it the CLI looks for a deployment named after the agent, `open-swe`, which does not exist.

## 1. The person's principal

The backend resolves each person's Agent Auth principal in the deployment's workspace with `MDA_RUNTIME_API_KEY`, so a dashboard follow-up on a channel's thread reads the person's user connections.
Set `MDA_WORKSPACE_ID` on the backend to the workspace id the deployment runs in (`$LANGSMITH_WORKSPACE_ID`) only when it is not the backend's own.
The key needs permission to manage the workspace's integrations or to create deployments; without it, such a follow-up reads none of the person's user connections.

## 2. The GitHub App's token: nothing to create

On `webhook`, deploy keeps the App's token under `mda/github-token`; on `channel_service`, Agent Auth keeps one on each installation, and the move deletes `mda/github-token`.
Agent Auth renews both, and the handler reads either with `github.installation_token()`.

Deploy this change first: `mda/channels/github.py` now asks for the App's repository permissions, and deploy renews the token with them.
Set the GitHub App's **Code scanning alerts** permission to **Read & write**, and have an organization admin approve the expanded permission for existing installations before deploying.
Check the deploy report lists contents, pull requests, issues, checks, security events and workflows as write, and statuses and actions as read; an installation that has not granted all of them keeps the old token.
Then check Agent Auth holds the deployment's App, which it stores as `mda/github-app/<deployment id>`:

```bash
uv run --project mda --locked ../scripts/langsmith-mda connections list --project mda --json \
  | jq -e --arg s "mda/github-app/$DEPLOYMENT_ID" 'any(.[]; .slug == $s)'
```

Sandboxes' GitHub tokens never come from this connection: the backend mints them and hands them to the sandbox's LangSmith proxy through its proxy callback.

## 3. `open-swe-github-<env>`: each person's GitHub, for the PRs they open

The environment's GitHub App is the OAuth client, so a person grants Robin's own App.
With the App's `GITHUB_APP_CLIENT_ID` and `GITHUB_APP_CLIENT_SECRET` in the shell or `mda/.env`:

```bash
uv run --project mda --locked ../scripts/langsmith-mda connections create "open-swe-github-$ENV" \
  --project mda --oauth github \
  --client-id "$GITHUB_APP_CLIENT_ID" --secret-from-env GITHUB_APP_CLIENT_SECRET
```

Add the redirect URI it prints (for example `https://api.smith.langchain.com/v1/agent-auth/oauth/callback`) to the GitHub App's **Callback URL** list, next to the dashboard's.
A person who has not granted it is asked to connect GitHub the first time a run opens a PR for them.
Only Slack can show that request today: a GitHub or Linear run links its pause to LangSmith Studio, which cannot resume with a person's grant, so the run stays paused.
Set `MDA_GITHUB_USER_CONNECTION=open-swe-github-$ENV` on the backend only once those channels can ask, or where Slack is the only channel.

## 4. The Linear app's token: nothing to create

On `webhook`, deploy keeps the app's token under `mda/linear-token`; on `channel_service`, Agent Auth keeps it on the app's installation.
Agent Auth renews both, and the automations read either with `linear.installation_token()`.
Linear holds one app token per app, so a client that requests its own for the same app, such as with client credentials, revokes the channel's.

Robin keeps no MCP servers on connections: runs' MCP servers come from LangSmith Managed Tools kits, which are managed in LangSmith.

## 5. Verify

```bash
uv run --project mda --locked ../scripts/langsmith-mda connections list --project mda --json | jq -r '.[].slug' | grep -E '^open-swe-'
```

`list` shows the workspace's slugs, not which deployment holds a credential.
A run whose tool says `no agent connection is set for slug '<slug>'` means this deployment has none: repeat that slug's step with this environment's `DEPLOYMENT_ID`.

## Local development

`langsmith mda dev` reads an agent-owned connection from `mda/.env` as `MDA_DEV_<SLUG>`, with `-` as `_` and `/` as `__`: `MDA_DEV_OPEN_SWE_EXA` and `MDA_DEV_MDA__GITHUB_TOKEN` (`gh auth token` works).
`linear.installation_token()` returns `MDA_DEV_MDA__LINEAR_TOKEN` there.
User-owned connections need a deployed agent.
