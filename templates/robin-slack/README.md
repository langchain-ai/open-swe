# Robin in Slack

Robin's coding agent as one Managed Deep Agent.
Mention it in Slack, it works in a sandbox, and it answers in the thread.

## Set it up

1. Add `LANGSMITH_ENDPOINT` and `LANGSMITH_WORKSPACE_ID` to `.env` in this folder.
   Outside US prod, also add `LANGSMITH_GATEWAY_BASE_URL`, for example `https://dev.gateway.smith.langchain.com`.
1. Add `ANTHROPIC_API_KEY` to your workspace's secrets in LangSmith.
1. Add `TOOL_KIT_ID` to `.env`: the ID of a tool kit you made in LangSmith for Robin, such as one with Linear and Notion.
1. Run `uv run ../../../scripts/langsmith-mda deploy`.
   `scripts/langsmith-mda` runs `langsmith mda`, the mda CLI built from this checkout (needs Go), against the SDK the template installs.
1. When it asks, create the Slack app and install it in your workspace.
1. Invite Robin to a Slack channel and mention it.

## Inputs

The template reads these variables when it builds and when it runs.
LangSmith's agent setup sets them at deploy; set them in `.env` when you deploy by hand.

| Variable | What it sets | Without it |
| --- | --- | --- |
| `AGENT_NAME` | The name the agent calls itself, and the Slack app's name, cut to Slack's 35 characters. | `Assistant` |
| `TOOL_KIT_ID` | The tool kit Robin uses. | No tools from LangSmith |
| `LANGSMITH_GATEWAY_BASE_URL` | The model gateway. | The US prod gateway |
| `MODEL_ID` | The model every run calls through the gateway, as `provider:model`, for example `langsmith:moonshotai/Kimi-K3` or `openai:gpt-6.2-sol`. Use `langsmith` for LangSmith-hosted models, or `anthropic`, `openai`, `fireworks` or `xai` with the provider's key in your workspace's secrets. | `anthropic:claude-opus-5-5` |
| `AGENT_ICON` | The Slack app's icon: one of the 16 presets in `channels/icons/`, named `<bird>-<style>` (birds `jay`, `puffin`, `kiwi`, `tawny`, `swift`, `heron`, `gentoo`, `emperor`; styles `light`, `dark`). Any other value stops the build with the list. | `jay-light` |

`template.json` tells LangSmith's agent setup what to set:

- `deploy_variables`: the variable that takes each value the setup knows (`agent_name`, `agent_icon`, `tool_kit_id`, `gateway_base_url`, `model`).
- `tool_kit.servers`: the servers the setup puts in the tool kit it makes for `TOOL_KIT_ID`.
- `build_variables`: the deployment variables this code reads while LangSmith builds it.
  The build gives the code no other variable.
  The Slack app's name and icon are set at build, so `AGENT_NAME` and `AGENT_ICON` are listed.

## Update your agent

After `mda deploy` succeeds, push your changes to `main` in your GitHub repository to update your agent.
If your deployment is connected to that repository and set to build on pushes to `main`, LangSmith Agent Server automatically redeploys your agent.
You don't need to run `mda deploy` again for those updates.

## Tools

- **GitHub:** Robin clones public repositories and hands back code changes as a patch.
- **Tool kit:** the tool kit `TOOL_KIT_ID` names.
  Robin uses each tool as the person who asked, and asks them to connect a tool that is missing.
  Without `TOOL_KIT_ID`, Robin has no tools from LangSmith.
- **Schedules:** ask Robin to follow up later or to repeat a task.
  These are the MDA SDK's schedule tools: each schedule belongs to the person who asked, so someone who hasn't linked their Slack account to LangSmith can't make one.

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
