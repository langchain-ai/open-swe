# AI Teammate in Slack

AI Teammate is a Managed Agent that works with your team in Slack.
Mention it in Slack, it works in a sandbox, and it answers in the thread.

## Set it up

The default path targets the [GCP US LangSmith Cloud installation](https://docs.langchain.com/langsmith/cloud-regions).
Your LangSmith organization needs a Plus or Enterprise plan with Managed Agents enabled.
With LLM Gateway credits, you don't need a provider API key or a `.env` file.

1. From this directory, run `uv sync`, then run the command under [Test](#test).
1. Run `uv run ../../../scripts/langsmith-mda deploy`.
   `scripts/langsmith-mda` runs `langsmith mda`, the mda CLI built from this checkout (needs Go), against the SDK the template installs.
1. If you aren't signed in to LangSmith, press **Enter** when prompted and approve the sign-in in your browser.
   You don't need a LangSmith API key.
   Choose a workspace if the CLI asks.
1. On a first deploy, after the Agent Server deploy finishes, when asked how to set up Slack, choose the recommended LangSmith-managed Slack app option if available.
   Open the link and approve the app in Slack.
   Keep the deploy session open: setup continues when Slack reports the approval.
   Redeploys to an existing deployment with Slack already connected skip this prompt and keep the existing Slack app.
1. Once `mda deploy` completes, DM AI Teammate in Slack or use the Studio link if shown.
   If you configured a tool kit, ask the agent to use one of its apps and follow any connection link it gives you.

### Deploy to another Cloud installation

Before deploying, set `LANGSMITH_ENDPOINT` and `LANGSMITH_GATEWAY_BASE_URL` in `.env` to the API and gateway URLs for your installation.
For example, for GCP EU:

```dotenv
LANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com
LANGSMITH_GATEWAY_BASE_URL=https://eu.gateway.smith.langchain.com
```

The CLI uses the endpoint to decide where to sign in.
The agent doesn't get the gateway URL from sign-in; without the override it calls the default US gateway.
Set `LANGSMITH_WORKSPACE_ID` only if you need to target a specific workspace instead of using the CLI's workspace selection.

### Model options

- **LangSmith hosted (default):** No API key needed with LLM Gateway credits.
  Leave `MODEL_ID` unset for **Kimi K3** (`langsmith:moonshotai/kimi-k3`), or set `MODEL_ID` in `.env` to `langsmith:moonshotai/Kimi-K3.1-Pro` (**Kimi K3.1 Pro**) or `langsmith:zai-org/GLM-5.3` (**GLM 5.3**).
- **Bring your own key:** Set `MODEL_ID` in `.env` to a supported `provider:model`—for example `anthropic:claude-opus-5-5`, `openai:gpt-6.2-sol`, `fireworks:accounts/fireworks/models/kimi-k3p1-pro`, or `xai:grok-4.7`—and [add the provider key to your workspace's secrets in LangSmith](https://docs.langchain.com/langsmith/llm-gateway-provider-authentication#add-a-provider-key).
  Don't put the key in `.env`.

## Inputs

LangSmith's agent setup can set these variables at deploy time.
For CLI deploys, use [`.env.example`](.env.example) to see which defaults you can override.
When customizing `AGENT_NAME` or `AGENT_ICON` in a CLI deploy, pass them in the deploy command's environment (for example, `AGENT_NAME="Maple" AGENT_ICON="jay-dark" uv run mda deploy`) in addition to `.env` so the Slack app build uses your selection.
The Slack app's display name and icon are applied when the app is first created; redeploying an existing deployment updates runtime settings (`AGENT_NAME`, `MODEL_ID`) without recreating the Slack app—update an existing app's name or icon in Slack, or deploy a separate Agent Server with `--name`.
Set `TOOL_KIT_ID` only if you want the agent to use a LangSmith tool kit, such as one with Linear and Notion.

| Variable | What it sets | Without it |
| --- | --- | --- |
| `AGENT_NAME` | The name the agent calls itself, and the Slack app's name, cut to Slack's 35 characters. | `AI Teammate` |
| `TOOL_KIT_ID` | The tool kit the agent uses. | No tools from LangSmith |
| `LANGSMITH_GATEWAY_BASE_URL` | The model gateway. For CLI deploys, set it only when targeting another installation. | The GCP US gateway |
| `MODEL_ID` | The model every run calls through the gateway, as `provider:model`. Use `langsmith` for LangSmith-hosted models, or `anthropic`, `openai`, `fireworks`, or `xai` with the provider's key in your workspace's secrets. | `langsmith:moonshotai/kimi-k3` |
| `AGENT_ICON` | The Slack app's icon: one of the 16 presets in `channels/icons/`, named `<bird>-<style>` (birds `jay`, `puffin`, `kiwi`, `tawny`, `swift`, `heron`, `gentoo`, `emperor`; styles `light`, `dark`). Any other value stops the build with the list. | `jay-light` |

### Icon presets

| Bird | Light (`<bird>-light`) | Dark (`<bird>-dark`) |
| --- | --- | --- |
| `jay` (default) | <img src="channels/icons/jay-light.png" width="40" alt="jay-light"> | <img src="channels/icons/jay-dark.png" width="40" alt="jay-dark"> |
| `puffin` | <img src="channels/icons/puffin-light.png" width="40" alt="puffin-light"> | <img src="channels/icons/puffin-dark.png" width="40" alt="puffin-dark"> |
| `kiwi` | <img src="channels/icons/kiwi-light.png" width="40" alt="kiwi-light"> | <img src="channels/icons/kiwi-dark.png" width="40" alt="kiwi-dark"> |
| `tawny` | <img src="channels/icons/tawny-light.png" width="40" alt="tawny-light"> | <img src="channels/icons/tawny-dark.png" width="40" alt="tawny-dark"> |
| `swift` | <img src="channels/icons/swift-light.png" width="40" alt="swift-light"> | <img src="channels/icons/swift-dark.png" width="40" alt="swift-dark"> |
| `heron` | <img src="channels/icons/heron-light.png" width="40" alt="heron-light"> | <img src="channels/icons/heron-dark.png" width="40" alt="heron-dark"> |
| `gentoo` | <img src="channels/icons/gentoo-light.png" width="40" alt="gentoo-light"> | <img src="channels/icons/gentoo-dark.png" width="40" alt="gentoo-dark"> |
| `emperor` | <img src="channels/icons/emperor-light.png" width="40" alt="emperor-light"> | <img src="channels/icons/emperor-dark.png" width="40" alt="emperor-dark"> |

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

- **GitHub:** The agent clones public repositories and hands back code changes as a patch.
- **Tool kit:** the tool kit `TOOL_KIT_ID` names.
  The agent uses each tool as the person who asked, and asks them to connect a tool that is missing.
  Without `TOOL_KIT_ID`, the agent has no tools from LangSmith.
- **Schedules:** ask the agent to follow up later or to repeat a task.
  These are the MDA SDK's schedule tools: each schedule belongs to the person who asked, so someone who hasn't linked their Slack account to LangSmith can't make one.

## Replies when the model can't be reached

When a model call fails, the agent tells the person why in the thread.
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

## License

[MIT](LICENSE)
