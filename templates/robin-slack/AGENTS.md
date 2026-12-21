# AGENTS.md

Use these instructions to set up Robin in Slack as a Managed Agent.
Install and test the template first, then offer a one-step default deploy or quick customization before deploying on the default US Cloud path.

## How to set up

1. Clone the repo and run `uv sync` from the template directory.
2. Run the command under "Test" in `README.md` and confirm it passes.
3. Before deploying, ask one short question offering two choices:
   - **Deploy with defaults:** `Assistant`, `Jay` light icon, and LangSmith-hosted `Kimi K3` (no API key needed with gateway credits).
     If the user chooses defaults, skip straight to deploy with no `.env` file and no further setup questions.
   - **Customize first:** Let the user say what they want to change in one reply (for example, name, icon and light/dark style, or model), or ask only about the items they want to customize.
4. Keep user-facing questions in plain language.
   Don't mention `AGENTS.md`, environment variable names (`AGENT_NAME`, `AGENT_ICON`, `MODEL_ID`), or raw model slugs in questions or option labels—translate the user's plain choices into configuration behind the scenes.
   Don't force all eight icons or every model into a narrow multiple-choice widget, and don't tell the user to type a raw `provider:model` string.
   Only show icon previews if the user wants to customize the icon (inline from `channels/icons/` if your chat client renders images or HTML, otherwise list the eight birds and offer to open `channels/icons/` or the preview table in `README.md`).
5. Map any customized choices behind the scenes:
   - **Agent name** → `AGENT_NAME` (up to 35 characters; default `Assistant`).
     Ask for a custom name in free text (leaving it blank keeps `Assistant`); if your prompt widget requires suggestions, use names from the UI's suggestions such as `Maple`, `Ripley`, `Dash`, `Juniper`, `Pepper`, or `Scout`—don't suggest `Robin`.
   - **Icon and style** → `AGENT_ICON=<bird>-<style>` (default `jay-light`; birds: `jay`, `puffin`, `kiwi`, `tawny`, `swift`, `heron`, `gentoo`, `emperor`; styles: `light` default, `dark`).
   - **Model** → `MODEL_ID`:
     - **LangSmith hosted** (no API key needed with gateway credits): `Kimi K3` (default; leave `MODEL_ID` unset or `langsmith:moonshotai/kimi-k3`), `Kimi K3.1 Pro` (`langsmith:moonshotai/Kimi-K3.1-Pro`), or `GLM 5.3` (`langsmith:zai-org/GLM-5.3`).
     - **Bring your own key** (follow up with a clean provider and model choice, then have the user add that provider's key to their LangSmith workspace's secrets themselves): Anthropic (`anthropic:claude-opus-5-5`, `anthropic:claude-sonnet-5-5`, `anthropic:claude-haiku-5-5`), OpenAI (`openai:gpt-6.2-sol`, `openai:gpt-6-luna`), Fireworks (`fireworks:accounts/fireworks/models/kimi-k3p1-pro`), or xAI (`xai:grok-4.7`).
6. Apply only non-default choices before deploying.
   If the user accepts defaults on the default GCP US Cloud installation, don't create a `.env` file.
   If they customize `AGENT_NAME`, `AGENT_ICON`, or `MODEL_ID`, write the chosen values to `.env`.
   When `AGENT_NAME` or `AGENT_ICON` is customized, also pass them in the deploy command's environment (for example, `AGENT_NAME="Maple" AGENT_ICON="jay-dark" uv run mda deploy`), because `mda deploy` reads the Slack app name and icon from the build process environment rather than `.env`.
7. Start the deploy command from "Set it up" in `README.md` in a user-visible interactive terminal or through your command approval tool.
   Keep the same deploy session open for the prompts below, and share any sign-in, Slack authorization, or Studio links the CLI prints so the user can open them directly.
   Only ask the user to run the command manually if you can't start a terminal they can interact with.

## Defaults

- Default choices are `Assistant`, `jay-light`, and LangSmith hosted `Kimi K3` (leaving `AGENT_NAME`, `AGENT_ICON`, and `MODEL_ID` unset).
- On the default GCP US LangSmith Cloud installation, don't set `LANGSMITH_ENDPOINT`, `LANGSMITH_WORKSPACE_ID`, `LANGSMITH_GATEWAY_BASE_URL`, or a LangSmith API key.
  No `.env` is needed unless the user picks a non-default option above.
- If the user is targeting another Cloud installation, follow the regional instructions in `README.md`.
  Don't guess their installation or send a regional deploy to the US gateway.
- Leave `TOOL_KIT_ID` unset unless the user asks to override it.
  Without a tool kit, Robin has no LangSmith tools.

## When the user needs to act

- Sign in to LangSmith in the browser when prompted and choose a workspace if the CLI asks.
  Cloud deployment requires a Plus or Enterprise organization with Managed Agents enabled.
- On a first deploy, after the Agent Server deploy finishes, when prompted for Slack setup, choose the recommended LangSmith-managed Slack app option if available.
  Open the authorization link, approve the app, and follow any remaining CLI prompts.
  Redeploys to an existing deployment with Slack already connected skip this prompt and keep the existing Slack app's name and icon; if the user wants a separate Slack app with a new name or icon, pass `--name <deployment-name>` on deploy, or have them update the existing app in Slack.
- If the selected LangSmith-hosted model can't run because the workspace lacks Gateway Credits and has no trial allowance, ask whether the user wants to add credits or switch to **Bring your own key**.
  If they switch, choose a supported provider model with them, set `MODEL_ID` in `.env`, have them add the matching provider key to their LangSmith workspace's secrets themselves, and deploy or redeploy.
- If the user picks **Bring your own key**, have them add the matching provider key to their LangSmith workspace's secrets themselves.

## Rules

- Never commit `.env` or secrets.
  Don't ask the user to paste secrets into chat.
- If a README step is wrong, missing, or unclear, tell the user what you hit.
  Don't silently work around it.
- Wait until Slack setup finishes and `mda deploy` completes before telling the user to DM the agent in Slack (the initial Agent Server deploy status prints before the Slack prompt).
  If they configured a tool kit, tell them they can connect its apps from that DM.
  Mention the Studio link if the CLI prints one.
- When you finish, tell the user what was deployed, what they still need to do, and any problems you found.
