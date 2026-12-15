# Robin in Slack, as one Managed Deep Agent

Robin's coding agent on its own: mention it in Slack (or DM it), it works in a sandbox MDA keeps for that Slack thread, and it answers in the thread.
It runs Robin's graph (`../../mda`, installed as `open-swe-runtime`); `standalone/backend.py` answers Robin's backend calls in process, so no Robin server or database stands behind it.

Its sandbox holds no credentials, so it clones public repositories on its own.
Each person's LangSmith tool kit (`tools/mcp.py`) lets it act as them, for example pushing and opening pull requests with their GitHub; without such a tool it hands changes back as a patch (`skills/share-a-patch`).

## Deploy

```bash
make -C ../.. mda-cli
uv run mda deploy
```

`make mda-cli` builds the `mda` CLI from this checkout, with the `mda build` fix this template needs, into the SDK the template installs.

`mda deploy` creates the Slack app from `channels/slack.py`; install it and invite it to a channel.
Models go through the LangSmith gateway on the deployment's key, which needs `gateway:invoke` (set `LANGSMITH_GATEWAY_API_KEY` if `LANGSMITH_API_KEY` lacks it).
Outside US prod, set `LANGSMITH_GATEWAY_BASE_URL` in `.env` to that installation's gateway, for example `https://dev.gateway.smith.langchain.com`.

## Test

```bash
make -C ../.. robin-slack-test
```
