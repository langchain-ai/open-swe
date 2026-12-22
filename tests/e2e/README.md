# Playwright E2E — the full Slack → implement → PR → reply flow

This drives the **whole happy path** through two mock UIs:

1. A user asks Open SWE to implement something in a **mock Slack** thread.
1. The **real agent** runs: its model loop on a local **Managed Deep Agents** server (the real `mda/` project), its tools and middleware on the backend (`langgraph dev`).
   It implements the change in a **sandbox MDA creates**, which a stand-in for LangSmith's sandbox service roots in a local temp dir, pushes a branch, and opens a PR on a **fake GitHub**.
1. It posts the PR link back to the **same Slack thread** — visible in the mock UI.

## What is faked vs. real

Only the **LLM** and the **external SaaS HTTP boundaries** are faked.
All agent code runs for real.

| Piece                                                            | Real or fake                                                               |
| ---------------------------------------------------------------- | -------------------------------------------------------------------------- |
| Slack webhook → `process_slack_mention` → run dispatch           | **real** (`openswe.webapp`)                                                  |
| `get_agent`, deepagents loop, tools, middleware, prompt          | **real**                                                                   |
| Managed Deep Agents runtime (`mda/`, compiled by `langsmith mda build`)    | **real**, served locally by `mda-dev.sh` on `E2E_MDA_PORT` (default 2025)   |
| `open_pull_request`, `slack_reply` tools                  | **real**                                                                   |
| Sandbox — LangSmith's sandbox service                           | **fake** (`sandbox_service.py`): MDA creates each sandbox, the backend reconnects by id; a sandbox is a shell rooted in a throwaway temp dir. `E2E_REAL_SANDBOX=1` keeps LangSmith |
| Git remote ("GitHub")                                            | **real git**, a local bare repo the agent clones/pushes                    |
| The LLM                                                          | **fake** — a scripted model (`fake_llm.py`) emitting a fixed tool sequence |
| `api.github.com` REST (PR create) + dashboard GitHub OAuth login | **fake** (`/fake-gh/...`), state rendered at `/mock/github`                |
| `slack.com/api` (post message, etc.)                             | **fake** (`/fake-slack/...`), thread rendered at `/mock/slack`             |
| Global execution tools, store records, snapshot naming + status       | **real**                                                                   |
| Electron UI, main process, IPC, git diff                         | **real**                                                                   |
| Pinned uv `dcode --acp`, tools, and local project                | **real**; only its model class points at `fake_llm.py`                      |
| LangSmith snapshot service (capture/delete)                      | **fake** (`patches.py`) — the stand-in sandbox has nothing to snapshot      |
| GitHub App token mint + installation lookup, `api.github.com/user` identity | stubbed (offline)                                              |
| GitHub webhook deliveries (CI, review, PR events)                | **real** channel API, routed as MDA does, driven by `POST /control/github-event` |
| Run-completion webhook (`/webhooks/run-complete`)                | **real** — LangGraph delivers it for every dispatched run; `langgraph.e2e.json` allows the loopback URL production rejects |
| Submitted PR reviews, conditional merge, collaborator permission  | **fake** (`/fake-gh/...`), enforcing self-approval and head-SHA rules      |
| Review page chat (the PR's `agent` thread) and its diff/comment/review tools | **real**; PR contents, compare and inline comments served by `/fake-gh`    |
| Review scout sandbox                                              | **fake** (`patches.py`) — provisioning fails after a delay, so a scout run ends in a known error |
| `users` rows + provider identities for the named test users      | **real** (seeded through `User.sign_in` / `link`)                          |

The fake GitHub/Slack stores are the single source of truth the mock UIs render, so what Playwright asserts on is exactly what the real agent produced.

The browser suite sets `MDA_AGENT_AUTH_PRINCIPAL_ID` to a synthetic local caller, using MDA's local-dev memory support.
The memory case writes a random number through the real file tool and recalls it from the model's hot-memory context in a different thread.
It does not verify deployed identity resolution, Slack DM authorization, or isolation between users: local-dev runs share that synthetic caller.

## Files

- `e2e_env.py` — env + constants set before any `agent.*` import (sandbox root, fake API URLs, isolated `GIT_CONFIG_GLOBAL`, bot-token-only mode).
- `fake_llm.py` — the scripted `BaseChatModel` (the only faked agent piece).
- `sandbox_service.py` — the stand-in for LangSmith's sandbox service, which both the MDA server and the backend open sandboxes through.
- `patches.py` — monkeypatches the boundaries (LLM, GitHub/Slack URLs, token mint).
  Every Open SWE thread runs on Managed Deep Agents, whose hooks the backend answers from `agent_catalog`.
- `mda-dev.sh` + `mda_entrypoint.py` — the Managed Deep Agents server: `langsmith mda build` output served by `langgraph dev` as `langsmith mda dev` serves it, with the fake model and loopback completion webhooks.
- `harness.py` — langgraph `http.app`: the real `openswe.webapp` plus the fake GitHub/Slack APIs, the mock UIs, and the control/compose endpoints.
- `fakes.py` — in-memory PR/Slack stores + git seeding of the bare remote.
  PR files carry a real per-file `patch`, so eligibility checks that read the diff see what GitHub would return.
- `langgraph.e2e.json` — backend dev-server config, with the same placeholder graph as production.
- `static/{slack,github}.html` — the mock Slack/GitHub UIs (external SaaS we can't run locally).
  The Robin UI is **not** mocked; see below.

## The UI and the specs

The Playwright specs, and the real Robin UI they drive, live in [`smith-frontend/robin-e2e`](../../../smith-frontend/robin-e2e/README.md).
Its `global-setup.ts` builds Robin's standalone bundle (`pnpm build:robin-desktop`), serves it on port 3100, and proxies every other path to this harness on port 2024, so the browser sees one origin.
Specs sign in as the desktop app does: `/control/login` returns LangSmith tokens from the fake LangSmith and sets no cookie, and Robin authenticates each request through LangSmith's `/auth` as in production.

## Run

From `smith-frontend/` (needs PostgreSQL, uv and the `mda` CLI; see that README):

```bash
pnpm test:robin-e2e
pnpm test:robin-e2e robin-e2e/tests/full_flow.spec.ts --headed
```

`pnpm run dev:mock` here starts this harness on its own, for poking at the mock UIs at `/mock/slack` and `/mock/github`.
