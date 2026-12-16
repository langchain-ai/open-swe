# Robin in Slack

Robin's coding agent as one Managed Deep Agent.
Mention it in Slack, it works in a sandbox, and it answers in the thread.

## Set it up

1. Add `LANGSMITH_ENDPOINT` and `LANGSMITH_WORKSPACE_ID` to `.env` in this folder.
   Outside US prod, also add `LANGSMITH_GATEWAY_BASE_URL`, for example `https://dev.gateway.smith.langchain.com`.
1. Add `ANTHROPIC_API_KEY` to your workspace's secrets in LangSmith.
1. Run `uv run ../../../scripts/langsmith-mda deploy`.
   `scripts/langsmith-mda` runs `langsmith mda`, the mda CLI built from this checkout (needs Go), against the SDK the template installs.
1. When it asks, create the Slack app and install it in your workspace.
1. When it asks, create the GitHub App and install it on the repositories Robin may use.
   Install it on one account only: Robin's commands fail until it is installed, and when it is installed on several.
1. Invite Robin to a Slack channel and mention it.

## Tools

- **GitHub:** Robin clones, pushes and opens pull requests as its GitHub App, on the repositories the App is installed on, private ones included.
  Anyone in your Slack workspace can have Robin push there, so pick those repositories with care and protect their main branches.
- **Tool kit:** each person connects their own tools in LangSmith, such as Notion or Linear.
  Robin uses them as that person, and asks them to connect a tool that is missing.
- **Schedules:** ask Robin to follow up later or to repeat a task.

## Replies when the model can't be reached

When a model call fails, Robin tells the person why in the thread.
To change what it says, add your own reply by cause to `standalone/model_failure_replies.py`; causes you leave out keep the default reply.

| Cause | When |
| --- | --- |
| `provider_key_invalid` | The model provider rejected the workspace's API key. Use `{provider}` to name it. |
| `provider_key_missing` | The workspace has no key for the model's provider. Use `{key_name}` to name it. |
| `agent_credential_rejected` | The model gateway rejected the agent's LangSmith credential. |
| `credential_rejected` | A credential was rejected, and the gateway did not say which one. |
| `model_access_denied` | A gateway policy does not allow this model. |
| `spend_limit_reached` | A gateway spending limit was reached. |
| `billing_policy_blocked` | A gateway billing or usage policy blocked the call. |

## Test

```bash
make -C ../.. robin-slack-test
```
