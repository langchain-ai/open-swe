# Robin in Slack

Robin's coding agent as one Managed Deep Agent.
Mention it in Slack, it works in a sandbox, and it answers in the thread.

## Set it up

1. Add `LANGSMITH_ENDPOINT` and `LANGSMITH_WORKSPACE_ID` to `.env` in this folder.
   Outside US prod, also add `LANGSMITH_GATEWAY_BASE_URL`, for example `https://dev.gateway.smith.langchain.com`.
1. Add `ANTHROPIC_API_KEY` to your workspace's secrets in LangSmith.
1. Run `make -C ../.. mda-cli` (needs cargo), then `uv run mda deploy`.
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

## Test

```bash
make -C ../.. robin-slack-test
```
