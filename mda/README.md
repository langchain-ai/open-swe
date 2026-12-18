# Robin on Managed Deep Agents

Robin's coding agent, pull request reviewer and review scout, packaged as one [Managed Deep Agents](https://docs.langchain.com/langsmith/python/managed-deep-agents-overview) project with a single graph, `open-swe`.
Each run's context names the kind of run it is (`agent`, `reviewer` or `review-scout`); the factory in `agent.py` builds the deep agent for that kind from it.

The model loop, its checkpoints, every tool call and the middleware around them run here.
The backend resolves each run's catalog as it starts the run, from the thread's settings, global defaults, the sender's access and the integrations their credentials reach (`openswe/agent_api/run_catalog.py`): its operations, its models and the rules of its middleware.
Every call MDA makes on the backend, the loop's and the tools', is a named endpoint of the typed API in `packages/runtime-api` (`runtime_api`), under `POST /agent-api/{endpoint}`, which both sides import, answered from the run token and the request on whichever backend replica it lands.
Each endpoint declares how long it may take and when it is sent again after a failed delivery.
Every call is authenticated with the run token.

- **Sandbox:** MDA names, creates, adopts, restarts and replaces each thread's LangSmith sandbox, one per thread.
  Every run has one: its thread's own, or a task worker's coordinator's; a run whose catalog names none fails as it starts ("This run has no sandbox").
  A sandbox the backend made before MDA owned them is adopted under its own name (`SandboxSpec.sandbox_id`), unless it is gone or another thread is bound to it, when the run starts in a fresh one.
  The catalog gives the options it is created with (the global execution image, VM size, TTLs, `preserve_memory_on_stop`), which apply only when MDA creates it, so a refreshed snapshot never strands a thread's work.
  The graph declares one sandbox, and MDA resolves each run's from the run's catalog (`define_sandbox(resolve=...)`, `rt/managed_sandbox.py`), once per run, at its first model call or sandbox use.
  Before `prepare`, the run opens the sandbox (`aopen` on `runtime.backend`), alongside reading its tool specs and sending what its outbox holds, and reports its name; the backend binds the thread to it (`sandbox_owner: mda`).
  Where preparing the run reaches no sandbox (`SandboxSpec.bind_after_prepare`, which the backend sets unless `MDA_BIND_SANDBOX_AFTER_PREPARE` is false), the run prepares and makes its first model call while the sandbox is opened, and reports it once it is open (`bind_sandbox`, `rt/sandbox_binding.py`): the backend binds the thread to it.
  The run's first tool call, whichever tool it is, waits for that, as does the run's end; a model call never does.
  A sandbox that could not be opened or bound then ends the run at its first tool call, which tells the person why, after the model's first reply rather than before it; a run that calls no tool ends normally.
  A review, a task worker, a thread with Slack files waiting to be written to its sandbox and a thread that moved are prepared in their sandbox, so they open it first.
  Each run readies the sandbox it opened, and a sandbox it replaces, with the bot's git identity and its work dir (`rt/sandbox_setup.py`): one command in the background, which only a tool that may change a checkout waits for.
  MDA runs no project hook as it creates or adopts a sandbox.
  The backend never connects to the sandbox to prepare a turn, only for the work of an operation.
  The sandbox's proxy config is the same on every run and holds no credential: the backend works it out as it plans the run (`SandboxSpec.proxy_config`) from the global proxy rules, the cloud identity rules the sandbox was created with (read from it once and recorded on the thread), and a LangSmith proxy callback for GitHub's hosts and the tool channel's (`openswe/sandboxes/proxy_callback.py`).
  MDA creates the sandbox with it and writes it before the first command it runs there in each run; LangSmith refuses a config that changes a sandbox's cloud identity rules, and this one never does.
  As a command calls GitHub or the tool channel, LangSmith's proxy asks the backend's callback, which answers for the thread bound to that sandbox (a task worker's coordinator), with a GitHub token scoped to that thread's repositories (a review's read-only on its pull request's repository) or the tool channel's capability; the proxy keeps an answer five minutes, and a sandbox no thread is bound to gets nothing.
  An eval harness's external sandbox keeps its own config: MDA opens it as an existing sandbox (`existing_sandbox`) with no proxy config declared, and leaves the one it has alone.
  A run on a sandbox whose cloud identity rules the backend can't read doesn't start.
  A run that prepares in its sandbox (a review fetching its pull request, a task worker, a Slack message's files; `bind_after_prepare` false) has MDA write the config there before it prepares, since preparing runs the backend's commands, which MDA writes nothing before; one whose write fails prepares with the sandbox reported unreachable.
  Nothing replaces an MDA-owned sandbox, neither the backend nor MDA: a thread and its sandbox are one, so a bound sandbox that is gone (`SandboxMissingError`) leaves the thread unable to run, and the backend tells the person to start a new thread.
  A tool MDA runs that finds the sandbox unreachable ends the run, and the backend tells the person through `sandbox_unreachable`.
  Threads the backend gave a sandbox keep it; a task worker works in its coordinator's MDA sandbox once the backend has attached it there.
- **Browser:** the coding agent (`agent`) gets Stagehand's `browser_run`, `browser_snapshot` and `browser_screenshot` tools, and MDA's `browser_record`, on one LangSmith browser per thread (`managed_deepagents.browser`), which shares the thread's sandbox's `localhost` and opens any site but LangSmith, Robin and Datadog, which the agent reaches through its integrations and the browser has no session for.
  A call that leaves a page on one of those answers with an error instead of what it returned, and blanks the page.
  An app-requested review gets the same tools on a browser isolated from the review's sandbox.
  The deployment's workspace needs the LangSmith browser beta.
  It has no `browser_handoff`: MDA's watcher run would start the run that wakes the agent when the user hands the browser back, and Robin runs only what its backend signs (`rt/browser.py`).
- **`catalog`:** the run's operations, subagents, models, sandbox and loop rules (`runtime_api.catalog.Catalog`), in every run's context: dispatch does not start a run it cannot plan.
  The context names the tools and carries none of their specs, since the Agent Server copies the context into every checkpoint; the run reads their specs and grants from the backend as it starts (`tool_specs`).
  The graph holds none of it: each model call is offered the run's own operations as tools under their in-process names, and LangGraph's tool node runs each call through the tool the run made for it (`rt/run_tools.py`, `rt/tools.py`), so the prompts, the transcript and the dashboard see what an in-process run shows.
  A tool call is this runtime's: it sends the operation its arguments and the run state its spec says it reads (`reads`, `reads_all`), and turns what it answers into the tool's result, the run state it changed, its stream events and the pull requests it opened, for the turn's git evidence.
  It also sends the credentials of the MDA connections the spec names (`connections`), read as the run (`managed_deepagents.connections`), which the backend hands that call's tool alone: the deployment's own always, and a person's own on a run that acts for one, who is asked to connect it if they have not.
  The backend names a person's connection only in the catalog of a run that acts as one (the run token's `acting_user_id`, never `user_id`, whom the run is only attributed to), so a run it starts for no one asks no one to connect it: on a channel's thread MDA reads it as its channel service principal (`mda:channel`), which reads no user connections, and on any other thread as the backend's own key, one principal all such runs share.
  A person's connection the run cannot read otherwise (no grant given, Agent Auth not reached) is left out, and the tool works as it did without; a call whose deployment connection is missing or unreadable fails and names it.
  The backend runs no tools node and no tool-call middleware.
  A tool that reads nothing of the backend's, which the backend marks (`runtime_runs`), MDA runs itself and answers as its operation would, byte for byte, reported to the transcript alike (`rt/local_tools.py`, `rt/local_results.py`): `web_search` (where `MDA_EXA_CONNECTION` names the Exa key, which MDA reads), `fetch_url` and `http_request`, whose requests go only to public addresses, each redirect checked (`rt/public_http.py`), and `slack_no_reply_needed`, `record_human_input`, `propose_review_comment` and `propose_pr_review`.
  A large search result or response goes to the sandbox MDA owns; a run without one calls those two as operations, and MDA calls any marked tool it does not have as one.
  An operation whose sandbox stopped answering ends the run; the backend has told the person.
  Tools the graph hides from the model are dropped from each request.
- **`search_tools`, `resolve_tool`:** the catalog leaves the run's integrations (MCP tools) out: hundreds of them would put about a megabyte in each run's context, which the Agent Server copies into every checkpoint.
  The backend keeps every tool the run started with in PostgreSQL by digest (`run_tool_sets`), which the run token signs and the catalog names (`tool_set`).
  The deployment reads each set once per process (`tool_set`) and `search_tools` searches it here, with the BM25 index in `runtime_api.tool_search.ToolIndex`; the backend serves no search.
  LangChain's `ToolSearchMiddleware` offers `search_tools` and, in traditional mode, `call_tool` (`rt/search_tools.py`), over the tools of the set the model isn't offered directly.
  The run calls a tool by the name a search gave it: `tools.<name>` in code mode for a tool it has none for, or a direct call by a name its tools don't have, is looked up in the set here, and only a name it has asks `resolve_tool` for the run's grant of it (`BackendTools` in `rt/run_tools.py`, through the vendored code mode's `resolve_tool`).
  A name that is none throws `TypeError` in code mode.
- **MCP servers:** the backend serves the LangSmith Managed Tools kits' tools as operations.
  The catalog can also name servers whose credential is an MDA connection (`mcp_servers`); the backend names none today.
  `rt/mcp.py` connects to each before the run's first model call, in a node of its own: it reads the credential with `managed_deepagents.connections`, lists the server's tools, and offers those the catalog allows under the backend's names to each model call, since `search_tools` finds only the backend's tools.
  Each call reads the credential again and sends it only to the server's HTTPS origin, at a public address.
  `ConnectionRef.for_mcp_server` lets a server receive only an `open-swe-mcp-<server>` connection, or `mda/linear-token` on Linear's MCP origin, `https://mcp.linear.app`, so no server gets a credential Robin or a channel reads for itself, such as `mda/github-token`.
  On the Channel Service there is no `mda/linear-token` for it to receive.
- **File and shell tools:** this runtime's own (`ls`, `read_file`, `write_file`, `edit_file`, `delete`, `glob`, `grep`, `execute`), run by `FileToolsMiddleware` (`rt/file_tools.py`).
  They run in the thread's sandbox.
  Around every call: an `execute` whose command names `push`, `gh` or `pulls` or nests three shells is first put to the backend's push and pull request guards (`check_shell`), a match wider than what they block; they may refuse it, or let an approved push run as they fixed it.
  The backend's `background_execute` and `monitor` operations put their commands to the same guards.
  Tool errors become results.
  Where the catalog lists the checks, a file posing as an image is not attached and reading a file loads the `AGENTS.md` files above it, or `CLAUDE.md` where a folder has none (`rt/validate_image_reads.py`, `rt/subdir_agents.py`).
  Commands get the backend's five-minute default timeout and a client-side deadline past it.
  The transcript hears of every call alongside it (`tool_started`, `tool_result`); each reply waits for the reports made before it.
  Code mode's calls skip the checks.
- **Memory:** `memory.py` enables MDA's durable memory: each person's own layer at `/memories/user/` and Robin's shared layer at `/memories/agent/`, each with its `AGENTS.md` loaded into the prompt.
  Both mount for Slack deliveries and for runs whose catalog memory scope is internal (`memory_is_internal`), never for other channels such as GitHub; `rt/memory_policy.py` checks every memory call against the run's scope, and MDA mounts a person's layer only for that person.
  MDA pins Robin's shared `AGENTS.md` per thread, by Context Hub commit and hash, never its text: a thread shows the version it first read for its whole life, summaries included, so no edit, its own or another thread's, breaks its prompt cache.
  When the file has a newer version, the thread's next run gets one `memory_update` notice for it after the run's input, which tells the agent to read the file; `Provenance.of` reads that notice as harness context, and the dashboard transcript hides it.
  A person's own `AGENTS.md` is read for each run and never kept in thread state.
  Storage and isolation are managed by MDA, not the sandbox or Robin's backend.
- **Skills:** public MDA `routes=` mounts organization and personal Context Hub backends (`rt/skills.py`).
  The backend's token-authenticated `runtime_api.skills` endpoint resolves personal authority from the saved private thread owner anew each run.
  Read-only route wrappers own fresh Hub snapshots per run; Robin refreshes checkpointed skill metadata and discovers the same mounts directly through public `CompositeBackend` and `FilesystemBackend` APIs, including bundled files in `mda/skills/`.
- **System prompt:** each call's system prompt goes in the order of how many runs share each part, for the provider's prompt cache (`rt/run_prompt.py`): the graph's instructions with what code mode and the browser add, the run's prompt (`ModelCall.system_prompt`), the run's skills, then what only the thread's prompt says (`ModelCall.thread_prompt`).
  For Anthropic the first two each end in a cache breakpoint; with the system prompt's end and the conversation's they fill the four a request may have, and the tools, sent first, need none of their own.
- **Loop:** `BackendRunMiddleware` (`rt/middleware.py`) prepares the run, reads its inbox and runs its loop:
  - `prepare`: before the run, on the backend: the turn's prompt, model and route, from what the run token says starting the run decided, never planning the run again.
    It writes the graph state the loop reads.
    The run then reports its start (`run_started`), behind which the backend opens the transcript turn and records the thread's model and usage, none of which the first model call waits for.
    The reviewer and the scout prepare from it too;
  - **Git evidence** (`rt/git_evidence.py`): the sandbox's checkouts are fingerprinted (`rt/sandbox_scripts/git_trace.py`) as the turn starts and before a model call that follows a file or shell tool, each in the background; a tool that may change a checkout waits only for the turn's first fingerprint.
    With the pull requests the run's operations open, they name the turn's `ls_git_repo` and `ls_git_branch` in its trace, reconciled after the run ends, so neither the run's end nor the thread's next message waits for the last fingerprint or the trace's update.
    A turn whose tools changed nothing waits for no fingerprint;
  - `inbox`, before each model call: only what was sent to the thread while the run worked (queued follow-ups and notes, event matches, task messages), read as the catalog's `InboxSpec` says.
    Once the model call goes ahead, the run hands the items back through `inbox_received`, alongside the call as the transcript's reports go, and the next read names what that receipt holds until the backend took it, so the backend receives it before reading; a run that ends first leaves them owed.
    A run started to carry events receives them at `prepare`;
  - `RunLoop` (`rt/loop.py`), around each model call, as the run's `LoopRules` say: the catalog's for the coding agent, whose rules depend on the run, and those of its kind (`rt/kinds.py`) for the reviewer and the scout, which every run of theirs follows: it ends the run where a rule says to (a scout with nothing to plan, a client's call still pending), adds the task context its catalog carries (a coordinator's first worker hands back the task it joined), picks the route (`rt/routing.py` classifies a new thread's request alongside preparing it) and picks the model, and assembles the system prompt and tool list.
    After an answer that calls no tool it asks again for the CLI result and the Slack reply the run owes, then posts the answer itself (`reply_on_behalf`).
    At the end it asks for the graph's own end-of-run work (`step_limit_reached`, `settle_review_check`, `finish_scout_plan`) and reports the run ended (`run_ended`: transcript, usage), and the run ends without waiting for either;
  - `model_result` (`ReportRepliesMiddleware`): the transcript and usage see each response;
  - **Reports:** the reports (`run_started`, `tool_started`, `tool_result`, `model_result`, `inbox_received`, `run_ended`) and the notices whose answer the run never reads (`sandbox_unreachable` and the end-of-run work) go through the run's outbox (`rt/outbox.py`): in the order they were made, batched into one `reports` call (`runtime_api.reports`) with whatever else waits, and sent again until the backend says it took them.
    Each carries a key unique in the thread, and the backend records a key once (`agent_report_receipt`), so a resend after a lost answer records nothing twice.
    What the backend has not taken rides in the run's graph state (`open_swe_outbox`), written with the reply, tool result or hook that made it, so a restarted process, or the thread's next run, sends it first.
    `run_ended` goes out after them;
  - a run started only to offload the conversation (`LoopRules.offload_conversation`) summarizes it before its first model call, as MDA's summarization would but whatever its length, and ends (`rt/offload.py`);
- **Subagents:** MDA runs `task` and its subagents.
  `RuntimeToolsMiddleware` reports each call to a tool MDA runs itself through `tool_started` and `tool_result`, so the transcript records the `task` call.
  Every call made from inside a subagent names the `task` call it runs in (`namespace`), and subagents hand their replies to `model_result` too.
  Their tool calls and replies therefore land under the `task` call, as in-process.
  Subagents start from the task alone: deepagents' `fork` mode would hand them this agent's middleware, `BackendRunMiddleware` included.
- **State:** graph state preparation and the loop write that MDA does not know rides in `open_swe_state` and goes back with every call.
  Custom stream events the backend emits are re-emitted here, so the UI gets them too.
- **MDA-native behaviour:** model-call shaping stays MDA's own: retries, the fallback model the backend names, call limits, caching, and automatic summarization.
  Innermost around every model call, subagents' included, `rt/model_calls.py` sends a history the provider accepts on replay (parallel tool results in call order, no empty Anthropic thinking blocks, no unresolvable OpenAI reasoning ids, no legacy Fireworks `function_call`) and fails an attempt that outlives 15 minutes, its retries included, with `ModelCallTimeoutError`.
  `rt/model_retries.py` owns up to five transient-error retries for OpenAI, Anthropic, Fireworks and Google GenAI; `rt/models.py` disables their SDK retries (Google counts total attempts, so receives one).
  A main-agent attempt on OpenAI that outlives 150 seconds, or whose stream goes 90 seconds without text, a reasoning summary or a tool call (`OPENAI_ATTEMPT_NO_OUTPUT_SECONDS`; a separate first-output window is capped by the overall attempt deadline), or whose tool call's streamed arguments end in 1,000 characters of whitespace, fails with `ModelCallTimeoutError` and logs what its callbacks delivered (`model_attempt_cut`).
  A streaming OpenAI or Anthropic attempt that sends no events at all for 120 seconds fails with the integration's `StreamChunkTimeoutError` (`stream_chunk_timeout`); any provider event restarts that clock, including ones the integration drops without output, so it does not end a stream that keeps sending events but no output.
  Either is retried once; a second such attempt goes to the fallback.
  Other integrations keep SDK ownership and receive no extra middleware retries.
  Backoff uses jitter and honors `Retry-After`, with at most 60 seconds of total retry sleep per provider call; an excessive hint fails rather than retrying before the provider permits it.
  Structured logs and `model_retry` custom events report retry counts and waits without including provider error text.
  An agent's call that still fails transiently (a timeout, a dropped connection, 429, 5xx, an overload) goes again, alternating between its model and the fallback model with waits of 0, 5, 15, 30 and 45 seconds, all within 45 minutes; once every attempt failed, the run ends with a message saying so.
  Each retry or failover marks the failed attempt's streamed message ids superseded, so the dashboard discards its partial text and unexecuted tool calls; failed attempts never enter graph history, and completed tools are never replayed.
  An error another attempt would repeat ends the run at once, after telling the backend why (`model_failed`), so the failure reply names it; a model the deployment may not use answers with that instead.
  A subagent has no fallback: its timed-out call becomes its answer, which its `task` call hands back to the agent that delegated it.
  A call to a model that reads no images (`reads_images` in the catalog's `RunModels`) goes to the catalog's vision model once the conversation holds an image.

- **One graph per graph and models:** `agent` is a `shared_factory`.
  MDA builds it only from what is the same for every run that plays the graph on the same models (`GraphInputs`: the graph, the run's models, and where its workers report), once per process for each distinct inputs, and shares its compiled graph between every such run, thread and person, and every read of a thread's state.
  Every graph has the same middleware, so a thread reads alike through any of them.
  Nothing built belongs to one run: each run reads its catalog as it starts, and its tools and middleware read the run in progress per call (`rt.backend.current_run`): the operations offered, the model a call is routed to, the skills, the loop rules, and the sandbox, which MDA resolves per call from the run's catalog (`rt/managed_sandbox.py`).

The run's context carries the signed run token and the run's catalog; the token carries the settings the run started with (`RunSettings`: source, draft preference, model, and the digest of its tools).
Runs normally trace into the MDA deployment's default LangSmith project.
Set the backend's `ROBIN_TRACE_PROJECT_GROUPS` to comma-separated `project-name:LangSmith-user-group-id` pairs to trace matching thread owners' runs only in the named project.
The first matching group wins.
Verified nonmembers and system-owned threads use the default project.
Routing never prevents a run from starting: a run whose owner or project can't be verified traces into the default project.
Keep it that way: a tracing problem must never stop someone's work.

MDA routes the run when its graph is built: `_inputs` sets the run's project in the LangSmith tracing context, so the tracer LangChain starts the run's root with sends the root and every child span there.
Pre-create each destination in the tracing workspace and verify its project permissions.
Enable the mapping only after the backend and all MDA replicas route runs this way.
Unset the mapping before rolling back.
Existing traces are not moved.
With routing enabled, dashboard and Slack send traces open in the project of the run they start: the thread owner's, or for a message that starts a thread, the sender's.
A send whose project can't be worked out traces to the default destination, as its run does.
A follow-up steers into the live run as it does unrouted: an owner's groups are taken not to change while a run is live.
An independent worker traces where its coordinator does: its launch carries the coordinator's project, and its later runs start through the backend, which routes them by their owner.
Use Robin automations instead of native Agent Server crons, which do not resolve current owner membership on each fire.
The backend reads the thread and run configuration from the token, never from the request body.
This deployment holds no GitHub, Slack or database credentials.

This directory is its own project and is never imported by the backend.
Its tests live in `tests/` here and run against this project's locked environment: `make mda-test` and `make mda-typecheck` from the repository root, which CI runs alongside the backend's.

## Routing

Every agent, reviewer and review scout thread runs here.
The backend refuses to start without `MDA_RUNTIME_URL`, and its thread router (`openswe.threads.router`), which serves threads from its PostgreSQL thread index, routes these threads' runs to this deployment:

- **Creating.**
  Every new thread is created here (`runtime: mda` in its metadata).
  Its runs are created on `open-swe`, with their configurable moved into the signed context.
  A protocol v2 `run.start` becomes such a run too.
  Threads created on the backend before it required MDA keep running there, and the router logs a warning each time one is used.
- **Forwarding.**
  Every run, state, history, stream and cancel request for an MDA thread is forwarded here.
  This covers the dashboard, the CLI and every backend client.
- **Indexing.**
  Thread reads and searches answer from the backend's thread index.
  A run started here marks the thread busy there, and the run-complete webhook settles it.

## Configure

The deployment's `.env`, forwarded as deployment secrets by `langsmith mda deploy`:

| Variable | Purpose |
|---|---|
| `OPEN_SWE_BACKEND_URL` | Public HTTPS origin of the Robin backend |
| `LANGSMITH_API_KEY` | Authenticates the LLM Gateway and tracing |
| `LANGSMITH_GATEWAY_BASE_URL` | Optional regional or self-hosted gateway host; defaults to `https://gateway.smith.langchain.com` |
| `LANGSMITH_GATEWAY_API_KEY` | Gateway key, the backend's; falls back to `LANGSMITH_API_KEY` |
| `MDA_SERVICE_SECRET` | Shared with the backend: MDA signs each call its channels make to the backend's endpoints with it, as Standard Webhooks does |
| `DD_API_KEY` | Optional, the backend's: the Agent Server runs under Datadog APM (`DD_SERVICE=openswe-mda`, the backend's `DD_ENV`), so a request's spans continue from the backend's `openswe` spans into this deployment and back |

The backend:

| Variable | Purpose |
|---|---|
| `MDA_RUNTIME_URL` | This deployment's URL; every new agent, reviewer and review scout thread runs here |
| `MDA_RUNTIME_API_KEY` | LangSmith service key the backend calls this deployment with |
| `MDA_WORKSPACE_ID` | This deployment's LangSmith workspace, if not the backend's; dashboard follow-ups on a channel's thread run as the person's principal there |
| `ROBIN_SKILLS_HUB_PREFIX` | Optional skill repository prefix; defaults to `robin-skills` in production and `robin-skills-<OPENSWE_ENV>` elsewhere |
| `MDA_DEPLOYMENT_ID` | This deployment's id (its `LANGSMITH_HOST_PROJECT_ID`; [CONNECTIONS.md](CONNECTIONS.md) shows how to look it up): the backend reads the Slack app's bot token from Agent Auth, where this deployment's Slack channel keeps it (`mda/slack-bot-token`), so a reinstalled app's token is set in one place, `langsmith mda deploy`'s. Unset: the backend's own `SLACK_BOT_TOKEN` |
| `MDA_LANGSMITH_PROJECT` | This deployment's LangSmith project (its `LANGSMITH_PROJECT`, the deployment name), where its runs are traced; the backend's trace links, costs, feedback and reviewer evals read runs there. Unset: the backend's `LANGSMITH_PROJECT` |
| `REMOTE_RUNTIME_TOKEN_SECRET` | Signs run tokens; comma-separated for rotation |
| `MDA_SERVICE_SECRET` | The same value as this deployment's; `/mda/channel-api/*` and `/github/channel/*` answer only calls signed with it |
| `MDA_BIND_SANDBOX_AFTER_PREPARE` | `false`: every run opens its sandbox, and the backend binds its thread to it, before the run prepares. Unset or `true`: a run whose preparation reaches no sandbox prepares and makes its first model call meanwhile, and its first tool call waits for the sandbox (`bind_sandbox`) |
| `MDA_GITHUB_USER_CONNECTION` | The deployment's user GitHub OAuth connection (`open-swe-github-<env>`): `open_pull_request` opens the requester's own PR with their grant there when it is the account Robin knows them by. Unset, or for another participant: their dashboard GitHub sign-in |

### Skill storage and rollout

Robin uses public MDA `routes=` and Deep Agents `ContextHubBackend`; no SDK changes are needed.
Bundled skills live in `mda/skills/` at `/skills/`.
Organization skills use `-/<prefix>` at `/organization-skills/`; personal skills use `-/<prefix>-user-<users.id UUID>` at `/my-skills/`.
The prefix is `robin-skills` in production and `robin-skills-<OPENSWE_ENV>` elsewhere (`robin-skills-staging`, `robin-skills-preview`, `robin-skills-local`), because Robin's environments share one LangSmith workspace; `ROBIN_SKILLS_HUB_PREFIX` on the backend overrides it.
The backend names each run's repositories in its `skills` answer, so the runtime needs no skill configuration of its own.
Personal access is resolved from the saved owner-private thread each run, including bot DMs.
Private personal automations started by a schedule or **Run now** can read the creator's skills when the run acts as that creator.
Shared threads, channels, event-triggered or system automations, and reviewers do not mount the personal skill library.
Runtime mounts deny mutation, take fresh snapshots each run and replace checkpointed discovery metadata.
Discovery uses the same routed backends plus bundled `FilesystemBackend` files; native middleware handles disclosure and pinning.
Sources are personal, organization, bundled (last matching name wins); the thread prompt stays after skills for caching.

A personal automation without admin access can use one owner-approved skill attachment on any trigger, including **Run now**.
In the dashboard API, pass `attached_skill: {name, sha256}` as an optional field on schedule creation or update.
The digest is SHA-256 of the exact UTF-8 `content` returned by the personal skills API, including frontmatter and line endings.
Robin copies just that revision of `SKILL.md` into the automation's run context and does not mount the personal skill library on attached runs.
Supporting files are not included.
Only attach content you are willing to share in the automation's outputs: event data is untrusted, and the model can quote the attached instructions.
Edits to the original skill do not change the copy.
Changes to the automation prompt or triggers require reapproving or removing the attachment.
Passing `attached_skill: null` removes the saved copy and pauses the automation; it does not recall a copy already loaded for a run.

Dashboard Skills and authorized personal/org tools remain a thin file CRUD shim: fresh `ContextHubBackend` per request, async list/read/write/edit of `<name>/SKILL.md`, writes of the files beside it, and delete of the whole `<name>/` folder.
`SKILL.md` has YAML name/description and instructions as body.
Edits leave the other files alone, and a new skill starts from an empty folder.
Organization writes remain admin-only, personal writes owner-only, with existing audit, limits and page response shapes.
Updates use full-content `edit`; the public backend owns commit retries and rejects edits whose old text changed.
Create/delete do not provide Robin-specific compare-and-swap guarantees: concurrent creation can upsert, and deletion can remove a newer version.
Manage skills in Context Hub for richer workflows.

On the **backend** only:

- `ROBIN_SKILLS_HUB_PREFIX` (optional): repository prefix overriding the per-environment default.
- `ROBIN_ORG_SKILLS_HUB_PREFIX` (optional): overrides that prefix for organization skills only.
  Robin's hosted staging and preview backends set it to `robin-skills` to share production's org repository.
  Outside production, an organization skills repository selected by this override is read-only through Robin; personal skills remain separate and writable.
  Existing staging and preview org repositories are not migrated.

Both prefixes must start with a lowercase letter and contain at most 40 lowercase letters, numbers, or hyphens.

On **backend and runtime**, for the same workspace:

- `LANGSMITH_ENDPOINT`: defaults to `https://api.smith.langchain.com`.
- `LANGSMITH_API_KEY`: service key allowed to read/create/update private Hub repositories.
- `LANGSMITH_WORKSPACE_ID` (or `LANGSMITH_TENANT_ID`): explicit workspace UUID.

Clients receive endpoint/key/workspace explicitly, never runtime-service credentials; missing configuration fails closed with no SQL fallback.
The public backend's SDK creates repositories private by default.
**Workspace-private is not owner-private**: members with Hub read permission, subject to ABAC, can directly read personal repositories; UUID names are not ACLs.
Do not store content requiring secrecy from those members.
Deployment reconciliation/deletion leaves these repositories alone; departing-user cleanup is a manual operator follow-up, including history.
Deleting a skill removes only its current `SKILL.md`, not old commits.

## Run locally

1. In the repository root `.env`, add `REMOTE_RUNTIME_TOKEN_SECRET` (any random string) and `MDA_RUNTIME_URL=http://localhost:2025`, then start the backend with `make dev`.
1. In `mda/.env`, set `OPEN_SWE_BACKEND_URL=http://localhost:2024`, `LANGSMITH_API_KEY`, and the model keys from the table above.
   Then run `make dev-mda` from the repository root: `langsmith mda dev`, with the `langsmith` CLI built from this checkout (`../scripts/langsmith-mda`, which needs Go).
   The key has to be an API key in `mda/.env` or the shell: a profile signed in with `langsmith auth login` (OAuth) cannot run `dev` until the runtime can sign in from a profile.
   Unset `ANTHROPIC_BASE_URL` in that shell if a tool such as Claude Code set it.
1. Use Robin as usual: your dashboard, Slack and GitHub threads run here.
   `uv run python -m evals.reviewer.run_eval --limit 3` runs reviews here without publishing to GitHub.

The browser E2E suite runs this project the same way, with a scripted model: `tests/e2e/mda-dev.sh`.

## Build and deploy

Each Robin backend calls its own MDA deployment, created with `langsmith mda deploy`:

| Deployment | Backend it calls |
|---|---|
| `open-swe-mda-staging` | `open-swe-staging-v2` |
| `open-swe-mda-preview` | `open-swe-preview` |
| `open-swe-mda-prod` | `open-swe-v3` |

Each deployment's configuration is `OPEN_SWE_BACKEND_URL`, `LANGSMITH_GATEWAY_API_KEY` and `MDA_SERVICE_SECRET`, in the project `.env` that `langsmith mda deploy` forwards as secrets, replacing any set before.
LangChain's deploy workflow, in its internal monorepo, takes each value from that environment's backend.
The gateway key is its backend's, so model calls count against that key's gateway spend cap; without it they fall back to the deployment's own LangSmith key and the workspace's cap.
Deploys fail if their gateway key is missing.
The backends' `MDA_RUNTIME_URL` and `REMOTE_RUNTIME_TOKEN_SECRET` live in their Terraform.
To deploy one by hand from the repository root, with `mda/.env` holding that deployment's backend URL, gateway key and `MDA_SERVICE_SECRET`:

```bash
cd mda
MDA_LANGGRAPH_API_VERSION="$(cat langgraph-api-version.staging 2>/dev/null || cat langgraph-api-version)" uv run --locked ../../scripts/langsmith-mda deploy --name open-swe-mda-staging --deployment-type prod
```

`../../scripts/langsmith-mda <command>` is `langsmith mda <command>`, with the `langsmith` CLI built from this checkout (`sdks/go/cmd/langsmith`; it needs Go).
It signs in with `LANGSMITH_API_KEY` from the shell or `mda/.env`, else with your `langsmith` profile.

The deploy workflow writes the deployed commit (`git rev-parse HEAD`) into `mda/.env` as `LANGSMITH_REVISION_ID`; a manual deploy sets it there too.
Each turn's root trace carries that commit as `revision_id`, an `environment` derived from the CLI-injected `MDA_DEPLOYMENT_NAME` (`open-swe-mda-prod` reports `production`), and the backend's current `LANGCHAIN_REVISION_ID` as `LANGSMITH_AGENT_VERSION` from the run's catalog, overriding whatever metadata queued work saved.

CI deploys, manual deploys and local commands all run `langsmith mda`, the Go mda CLI built from this checkout, against this project's locked environment.
`managed-deepagents` is langchainplus's own `sdks/managed-deepagents`, installed editable from the same checkout (`[tool.uv.sources]` in `pyproject.toml`); the backend installs the same tree ([`vendor/README.md`](../vendor/README.md)).
Robin therefore runs MDA as it is on the commit it deploys from, and a change to the SDK deploys Robin's MDA runtime and backend like a change to Robin.
`langsmith mda build`, `dev` and `deploy` bundle the installed runtime, so what deploys is exactly that tree.
A change to the SDK's own dependencies needs both projects relocked (`uv lock` here and in the parent directory); `--locked` rejects an out-of-date lockfile.
`langchain-quickjs`, the code mode, is vendored in [`vendor/langchain-quickjs`](../vendor/README.md) and managed with `uv run scripts/vendor.py`.
Keep `deepagents` exactly pinned and refresh `mda/uv.lock` when bumping it; `--locked` rejects an out-of-date lockfile.

Nothing here is generated from the backend: operations, subagents and models come from each run's `catalog`, typed by `runtime_api`.

Locally, each fresh `langsmith mda dev` start rebuilds `.mda/build` and starts with empty checkpoints.
MDA's dev server also refuses loopback webhooks, so the completion webhook (`COMPLETION_WEBHOOK_URL`) needs the backend at a non-loopback URL.

### Agent Server version

`mda/langgraph-api-version` sets the Agent Server version Robin's MDA runs, so Robin can try a release before MDA's default moves to it.
The deploys, `make dev-mda` and `tests/e2e/mda-dev.sh` pass it to the CLI as `MDA_LANGGRAPH_API_VERSION`; an empty file means MDA's default.
A non-empty `mda/langgraph-api-version.<environment>` overrides it for that environment's deploy only, where `<environment>` is the deploy workflow's matrix name: `robin-staging` is the MDA behind beta Robin, `staging` is `open-swe-mda-staging`.

## Who a channel's run is for

Before every run a channel starts, MDA asks the backend who its verified sender is (`resolve_user` in `identity.py`, the backend's `POST /mda/resolve-user`, signed with `MDA_SERVICE_SECRET` as the channel endpoints are).
The backend maps the sender as every other ingress does (`User.for_person`): a Slack account linked in the sender's own workspace (a link that names no workspace matches no one), a GitHub user by their numeric id, or a Linear user by email.
A match runs as that Robin user (`{"type": "user", "id": <users.id>}`), the principal a trusted-backend call for that id gets, so one person is one principal on every channel.
Anyone else is answered `null`, as is every sender while the backend can't read its users: MDA runs a verified person as their own GitHub, Linear or Slack principal, which owns no user connections, and a bot, an app or a sender the channel couldn't verify as the channel.
The channel endpoints still gate the run and ask the person to connect their account.

The backend's own runs and answers on a channel's thread go through MDA's trusted-backend ingress (see [Linear](#linear)).
One a person started themselves, a dashboard follow-up or answer, runs as the principal that person's channel runs have (`MDA_WORKSPACE_ID`).
Every other one runs as MDA's channel service principal, `mda:channel`, which owns no user connections: stops, system runs, a machine's answers, a message an agent relays, and runs the backend starts for a person it only attributes them to, such as a wakeup, an event match or a task message.
So does one for a person whose principal Agent Auth can't name, and then its run token acts as no one either (`acting_user_id`).
User-owned connections depend on it: any other id there is a person to MDA, so on Slack threads every such run would share that id's grants.

## Linear

The deployment's Linear channel (`channels/linear.py`) is how Robin works in Linear.
Mentioning the app on an issue, or delegating the issue to it, opens an agent session.
Each session is its own conversation: the channel starts its runs on the session's own thread, so the answer, Stop, interrupt notices and errors reach the session.
A reply in the session is the next run there; a new mention on the same issue opens a new session and thread.

The channel verifies each delivery (Linear's signature and timestamp), and its handlers decide here what it starts.
They ask the backend only for what needs Open SWE's data or signing key, through the typed channel API (`runtime_api.linear`, `POST /mda/channel-api/{endpoint}`), which answers only calls MDA signed with `MDA_SERVICE_SECRET`.
Every handled delivery goes to the event log once per delivery ID, which wakes the threads that listen for Linear events.
The first call for a delivery carries it, so each event takes at most two calls; `record_linear_delivery` logs one that asks nothing else, such as `Comment.create`.

**Agent sessions** (`rt/linear.py`):

1. `linear_session_facts`, which also logs the delivery: whether the turn's author has signed in to Open SWE with the email Linear knows them by; what the session's thread already works in; the author's and the instance's default repositories; and which repositories Open SWE may work in.
1. The handler picks the repository (the turn's, the thread's, the issue's, then the defaults), and checks the allowlist.
   When nothing can start, it tells the session why: the author must sign in first, no repository is named, or the one named is outside the allowlist.
1. `plan_linear_session`: the backend checks the author and the repository again, since the channel's choice grants nothing, indexes the thread and signs its run context.
1. The handler writes the run's input: the `linear-issue` prompt (`prompts/`) and the backend's input message envelope, copied in `rt/input_messages.py`, with the images the issue and the turn show, fetched only over HTTPS from public addresses (`rt/images.py`).
   It starts the run with the backend's context, metadata and run-complete webhook.

**Automations** (`rt/linear_automations.py`): an issue created, or one that gained a label, may fire the team's Linear automations.

1. `linear_automation_rules`, which also logs the delivery: the team's enabled automations, their prompts and Linear triggers, and whether the issue's creator is an Open SWE user.
1. The handler matches the event against them: the event, the labels the issue carries or gained, the project.
   For each match it writes the run's prompt: the `linear-automation-event` prompt (`prompts/`) with the automation's own, and the issue, fenced as untrusted unless its creator is an Open SWE user (`rt/untrusted.py`).
1. `plan_linear_automations`, once for every match: for each, the backend checks the automation has a trigger on that team and event, claims it once per delivery within its hourly cap, and signs its run's context.
1. The handler starts each run on a thread of its own for that automation and delivery, so automations never touch the issue's conversation, and a redelivery starts nothing twice.

The copies in `rt/` are AGENTS.md's exception for channel input.

Threads of Linear sessions belong to the channel, and MDA scopes threads by owner.
The backend reads them as LangSmith Studio does (its LangSmith key with `x-auth-scheme: langsmith`).
It starts, answers and stops runs on them through MDA's trusted-backend ingress: `x-mda-ingress-secret` (the deployment's `MDA_INGRESS_SECRET`, which deploy sets to the `MDA_SERVICE_SECRET` value the two share) with the reserved headers naming the conversation that owns the thread, read from its `owner` on MDA.
A follow-up from the dashboard lands on the same thread, which stays the conversation's.
Copies and crons of these threads are refused.
Each run carries the backend's run-complete webhook, so `/webhooks/run-complete` completes it as it does the backend's own runs.
The channel reports failures in the session itself.

`langsmith mda deploy` sets up the Linear app, which takes a Linear workspace admin; see [Linear](../docs/INSTALLATION.md#linear).

## GitHub

The deployment's GitHub channel (`channels/github.py`) receives every delivery of Robin's own GitHub App and forwards each one to the backend before anything else reads it (`forward_to`): the body and GitHub's headers unchanged, signed with `MDA_SERVICE_SECRET`, to the backend's `/mda/github/deliveries`.
Every event the App is subscribed to reaches the backend that way, typed by the SDK or not.
The backend logs the delivery once and answers; after answering it picks and runs its own work for it (`openswe/github/work.py`), once per delivery: the merge queue wakeup, the agent thread's pull request state and usage, approvals withdrawn on a push, review guides paused, reviews and re-reviews, walkthroughs, the reviewer's watch, review threads resolved or unresolved, human review requests settled, completed reviews recorded and CI wakeups.
MDA answers GitHub only once the backend has answered, so a delivery the backend didn't take fails on GitHub and starts nothing; GitHub doesn't send it again on its own, so redeliver it from the App's advanced settings once the backend is back.

The channel's handler (`rt/github.py`) takes only the events that may start an agent run (`rt/github_routes.py`), and asks the backend's typed channel API (`runtime_api.github`) only for what needs Robin's data:

- `github_delivery_facts` answers whether the delivery's repository has an integration binding, whether the allowlist takes it, whether the public-repository gate turned its sender away, and the handles that mention Robin; it logs and runs nothing.
- An issue opened, or a pull request opened, closed or merged, fires the repository's automations (`rt/github_automations.py`): `github_automation_rules` answers the repository's enabled automations, the events each fires on, and whether the issue's or pull request's author is a Robin user; the handler matches them and writes each run's prompt (`prompts/github-automation-event.md.jinja`), fencing the issue or pull request as untrusted unless its author is a user.
  `act_on_github_delivery` checks each automation fires on the delivery's event in its repository, applies the public-repository gate to pull requests, claims each once per delivery and signs its run on a thread of its own.
  An automation that fails fires nothing and stops nothing else.
- A `@robin-agent` mention (or a legacy handle) on an issue, in its title or body or in a comment, starts the coding agent's run on the issue's conversation, the channel's own thread (`rt/github_issues.py`).
  `github_issue_facts` answers which of the people the prompt quotes are Robin users, whether the sender's email is known, whether a run already took the issue in; the handler writes the run's input: on a new conversation the issue (`prompts/github-issue.md.jinja`) and every comment, read with the token of the App's installation the delivery came from (`github.installation_token()`), on a later one the person's own message, anyone who isn't a user fenced as untrusted.
  `act_on_github_delivery` checks the commenter and the public-repository gate again, indexes the thread and answers with the run context with a run token signed for the thread, the run metadata and the run-complete webhook; the handler then reacts 👀 to the comment, as the App.
  A new mention interrupts the run in progress, as before; while the thread waits on an interrupt it only answers whether Robin acts, so the channel points the issue to the decision.
- A pull request comment, review or review comment goes to `act_on_github_delivery` to route; its run the backend still writes: it reads the pull request's comments with the person's own token and keeps a private thread's to the comments of its owner.

The channel takes the App's own issues and pull requests too (`include_own_events`), so the agent's own pull requests still fire automations, and the backend gets every delivery either way; the handler skips the App's own comments and reviews.
Its threads are the channel's, as Linear sessions' are: the dashboard continues them through MDA's trusted-backend ingress, and they're completed through `/webhooks/run-complete`, which also posts Robin's failure reply on the issue, as before.
A handler's backend call that fails starts nothing, and MDA logs why.

The channel uses Robin's own GitHub App: `langsmith mda deploy` brings it (App ID, private key, installation ID and webhook secret) and points its webhook at `<deployment>/channels/github/events`.
A deployment whose deploy kept the App's webhook at the backend (`MDA_GITHUB_WEBHOOK_ELSEWHERE`) keeps it there until it moves: change it once in the App's settings, or run `langsmith mda deploy` in a terminal and confirm the move.
Move it right after deploying this change, since the backend no longer serves `/webhooks/github`.

Without a terminal, deploy brings the App from `MDA_GITHUB_APP_ID`, `MDA_GITHUB_APP_PRIVATE_KEY_FILE`, `MDA_GITHUB_APP_INSTALLATION_ID` and `MDA_GITHUB_WEBHOOK_SECRET`, all or none, and hands them to Agent Auth only.
Both deploy workflows set them for a deployment that has no App yet: the App and installation IDs are the ones its backend uses, and the key and webhook secret come from the `MDA_GITHUB_APP_PRIVATE_KEY_<ENVIRONMENT>` and `MDA_GITHUB_WEBHOOK_SECRET_<ENVIRONMENT>` repository secrets, the same values as the backend's `GITHUB_APP_PRIVATE_KEY` and `GITHUB_WEBHOOK_SECRET`.
A deployment that already has its App keeps it.
Without them, the deploy of a deployment with no App fails before uploading anything.

The channel asks for the App's repository permissions (`app.permissions`), and deploy renews the token it keeps at `mda/github-token` with them only where the App's installation grants them and the App is installed once; its report names the token's permissions.
Under `langsmith mda dev` the token comes from `MDA_DEV_MDA__GITHUB_TOKEN`.

`OPEN_SWE_GITHUB_TRANSPORT`, set per environment by the deploy workflow, picks whether the App's webhook reaches the channel straight from GitHub (`webhook`) or through LangSmith's Channel Service (`channel_service`); an issue's thread is keyed the same on both, so a conversation continues across the move.

## Slack

The deployment's Slack channel (`channels/slack.py`) takes the Slack conversations it can start; every other conversation stays on the backend's own Slack intake.
Robin's Slack app delivers its events and clicks to LangSmith Trigger Server, which verifies each request and hands it to the channel.
The backend forwards nothing: an environment whose Slack app still points at the backend's `/webhooks/slack` (local development, the e2e suite) is answered by the backend alone.
The channel decides what a message starts from the message itself.
Later messages in that Slack thread, and Slack's Stop, reach it the same way.
A listening channel's untagged messages start conversations too, each Slack thread its own; the channel's integration binding sets its conversation mode.
A concierge DM is one conversation for the whole DM: a DM no thread holds yet goes to MDA as a whole, bound for Slack's `0` timestamp to the DM's thread (`uuid5` of `slack:v1:{app}:{team}:{channel}:0`), and each Slack thread a message opens in it is bound to that thread too, so Slack's Stop there and the handler's question find it.
The handler starts each of the DM's runs on that thread (`thread: {"mode": "persistent", "id": ...}`), so Stop in a Slack thread cancels only the runs that thread started; the run context names the Slack thread the agent answers in.
Trigger Server verifies the request as if Slack had sent it and hands the message to the channel, whose handler (`rt/slack.py`) decides what it starts, as `/webhooks/slack` decides for the backend's own conversations, and builds the turn's prompt from the Slack thread, read with the Slack app's bot token (`slack.installation_token()`; `rt/slack_prompt.py`, a copy of the backend's builder; `rt/slack_message.py`, of its message parser).
It asks the backend only for what needs Robin's records: `slack_message_facts` (is the channel external, a DM, a listening channel; concierge mode; the bot allow-list; a solo follow-up; who holds the conversation) and then `start_slack_turn`.
A message the backend answers itself isn't the channel's to start (one in a conversation the backend holds, a breakout naming a channel with nothing to do there, a web question with nothing to ask): the handler hands it back to the backend's `act_on_slack_message` with Slack's event, and the backend answers it as `/webhooks/slack` always has, never sending it to MDA again.
That is the only way the backend hears those messages.
`start_slack_turn` gates the turn as the backend gates its own Slack runs (a person without a usable GitHub account gets a reply saying so, and the conversation stays unclaimed), binds a new conversation's Slack thread to the thread MDA's channel keys it by (`uuid5` of Trigger Server's `slack:v1:{app}:{team}:{channel}:{root_ts}`) and indexes it as the channel's, writes the thread's metadata, signs the run, and answers what the prompt needs from its records: logins, the people a private thread may quote, the channel's context block, a review card's pull request, where a DM started.
A `/btw` question, a breakout and a move come back built, as the backend always built them.
The handler leaves out of the prompt what the thread already holds, from `thread.get_state()`, Agent Server's state as LangGraph's `threads.get_state` reads it (MDA [#1231](https://github.com/langchain-ai/managed-deepagents-sdk/pull/1231)).
A person's edit of a message the conversation holds goes to the `edit` handler (MDA [#1175](https://github.com/langchain-ai/managed-deepagents-sdk/pull/1175)): an edit of its text by its author, of a message the thread's state shows the agent got, becomes `start_slack_turn`'s `edit`, which gives the agent the correction as the backend does, a note for the run in progress or a turn of its own.
An unfurl, another author's or a bot's edit, and a concierge DM's edits start nothing; deletions start nothing, as on the backend.
Reactions reach the `reaction` handler, which hands them to the backend's `/mda/slack/reactions`: it records a feedback reaction on the run that posted the message and treats the summon reaction as its reactor tagging Robin, as `/webhooks/slack` does, and starts no run of MDA's.
A mention, a direct message or an explicit request redirects the thread's run in progress (`interrupt`); any other follow-up waits its turn behind it (`enqueue`), as on the backend's own Slack threads.
The agent replies with Robin's Slack tools (`auto_post=False`), and the channel shows the run's status and Stop.

Every Slack click goes to the channel too, from Trigger Server's interactivity URL.
Option lists (`block_suggestion`) and modals the backend opened itself stay on the backend.
"Explain this" comes to the channel's `shortcut` handler (MDA [#1175](https://github.com/langchain-ai/managed-deepagents-sdk/pull/1175) with LangSmith Trigger Server forwarding `message_action`), which hands it to `act_on_slack_click` too.
A click Slack delivers to the backend's `/webhooks/slack/interactivity` instead is acted on there.
A channel's own changes (created, renamed, archived, unarchived, deleted) reach the channel's `channel` handler once Slack's Events URL points at Trigger Server (MDA [#1175](https://github.com/langchain-ai/managed-deepagents-sdk/pull/1175), LangSmith Trigger Server [#57973](https://github.com/langchain-ai/langchainplus/pull/57973)); it hands them to the backend's `/mda/slack/channel-events`, which keeps the channel directory and joins channels a channel name rule matches, as `/webhooks/slack` does, and starts no run.
The handler (`rt/slack_clicks.py`) takes the clicker Trigger Server verified, refuses an option meant for someone else and a Retry by anyone but its requester (an ephemeral reply, nothing started), and updates the clicked message through its `response_url`; Retry removes its button before anything runs.
The backend's `plan_slack_click` finds the click's conversation from its own bindings, acts on each clicked message once (a call MDA sends again under its `webhook-id` gets its run again), decides a workflow push under its lock, finds the message a Retry sends again, and builds and signs the run, which redirects or waits as a message would.
A Retry button carries its fields in its value, with no token: Slack signs the click, and only Robin's own message carries the value.
Every other click, and one in a conversation the backend holds, the handler hands to the backend's `act_on_slack_click` with Slack's payload as Trigger Server forwarded it: the backend acts on it as it always has, as the clicker Trigger Server verified, once per call.
That covers the review cards (votes, sign-ups, picks, dismissals), act-as approvals, suggested actions and run feedback.
A review card's modals (another channel to send it to, a pick's Decline and Snooze) open through Trigger Server: the button's `action_id` is `mda_modal::<name>:<id>` and its value the view, whose inputs are required, since Trigger Server answers Slack before the backend sees the submission.
The submission reaches the handler as a click on the button's Slack thread.
Answers to review clicks, and their updates to the clicked message, go through the click's `response_url`.
It adds no reaction to the message that starts a run (`reactions=False`).

Trigger Server's Slack events URL is the same on US LangSmith for every environment: it routes each request by its Slack app.
An environment whose Slack app isn't registered with Trigger Server points that app at the backend's `/webhooks/slack`, and the backend handles its conversations as before MDA.

A message in a conversation the channel holds that Slack delivers to the backend instead starts nothing, and the backend replies in the Slack thread with an error id.
When building a turn's run fails, the backend replies in the Slack thread with an error id, as for its own runs.
A message lost between Trigger Server and the channel (a deployment restart) is lost: an accepted risk, as for every channel.
When MDA retries `start_slack_turn` (same `webhook-id`), the backend builds the run again, but answers a decline once.
Each answer without a run logs its `no_run_reason`.
A GitHub issue mention MDA's channel never takes gets a 😕 on its comment.

A `/btw` question, a breakout into a new thread and a `/breakout:web` question branch off the conversation they're sent in (`openswe/slack/forks.py`).
Each runs on a new thread of its own, which belongs to the person who asked.
When MDA's channel holds that conversation and the person may read its thread (a private thread's owner), the Slack handler starts the new thread with the conversation thread's state, read with `thread.get_state()` (`branches_conversation` on `start_slack_turn`'s answer): it knows what the agent did there, and its first turn adds only the Slack messages the agent never got.
The new thread is the channel's, so MDA can start its runs; an Agent Server copy of the conversation's thread would keep the conversation as its owner, and MDA would refuse the run (409).
Otherwise the branch is seeded from the Slack thread as before.
The original thread and its running work are left alone.

Which conversations go where (`_decide` in `mda/rt/slack.py`):

| Goes to MDA | Stays on the backend, and why |
|---|---|
| An @mention of Robin in a channel, by a person or a bot on Robin's allow-list, as a new message or in a thread Robin isn't in yet |  |
| A person's DM to Robin (a thread per message) | Breakouts, `/btw`, slash commands |
| A listening channel's untagged messages, each Slack thread its own conversation, using the channel's integration mode | Every conversation the backend already holds, a concierge DM included: one never moves. MDA's channel hands their messages back (`act_on_slack_message`) |
| A new concierge DM, as one conversation on one thread | Option lists the backend loads (`block_suggestion`) |
| Every later message in those conversations, and Slack's Stop | Reactions (`:x:` stop, feedback), edits and `thread_broadcast` replies: Trigger Server doesn't take them. In MDA's conversations these do nothing yet; Slack's Stop works |
| Every click: the agent's options, workflow push approvals and Retry in those conversations start their run in MDA; the backend acts on every other one (`act_on_slack_click`) | Modals the backend opened itself, before their cards opened them through Trigger Server |

`langsmith mda deploy` registers each environment's own Slack app with Trigger Server from `MDA_SLACK_BOT_TOKEN_<ENV>` and `MDA_SLACK_SIGNING_SECRET_<ENV>` (repository secrets; an app can be registered to one deployment only).
Trigger Server keeps an app once registered, so later deploys need neither.
Preview deploys run labeled PRs' code and never get them: register the preview's app once from a trusted checkout, with `mda/.env` as above plus the preview app's `MDA_SLACK_BOT_TOKEN` and `MDA_SLACK_SIGNING_SECRET`, by running the hand deploy for `open-swe-mda-preview`.

An environment's Slack conversations go to MDA once `langsmith mda deploy` has registered its Slack app (without a terminal it prints no Slack URLs).
To keep an environment on the backend, leave its `MDA_SLACK_*_<ENV>` secrets out of its deploy and point its Slack app's URLs at the backend's `/webhooks/slack` and `/webhooks/slack/interactivity`.

### Trigger Server or the Channel Service

`OPEN_SWE_SLACK_TRANSPORT`, set per environment by the deploy workflow, picks whether the Slack app's events reach the channel through Trigger Server (`trigger_server`, the default) or LangSmith's Channel Service (`channel_service`); the backend's own `OPEN_SWE_SLACK_TRANSPORT` must match.
On the Channel Service, Agent Auth keeps the bot token on the app's installation, which only the deployment may read: the handlers read it with `slack.installation_token()`, and the backend reads its own `SLACK_BOT_TOKEN` and won't start without it.
Move the same Slack app: the Channel Service keys each Slack thread as Trigger Server does (`slack:v1:{app}:{team}:{channel}:{root_ts}`), so conversations continue across the move.
The first `channel_service` deploy stores the app from `MDA_SLACK_BOT_TOKEN` and `MDA_SLACK_SIGNING_SECRET`; then point the app's Event Subscriptions and Interactivity request URLs at the URLs deploy prints, and have Slack verify them.

## Observability

Each deployment's runtime logs (its API and queue replicas) are in LangSmith: the deployment's **Logs** tab, or the LangSmith MCP tools `list_deployments` (find the deployment by name) and `get_deployment_logs`, which filter by `run_id`, a text `query` such as a thread id, time range and level (`sort_order: asc` reads a run in order).
The `langsmith` CLI has no command for them yet.
Filtering by `run_id` gives the run's own lines; a thread's `/state` and `/stream` requests carry no run id, so search for the thread id.

The lines worth knowing, each with its attributes (`run_id`, `thread_id`, `request_id`, `langgraph_node`, …):

- `Created run` (API replica): the backend's `POST /threads/{id}/runs` arrived.
- `Dequeued run for background worker`, then `Starting background run` with `run_queue_ms` (queue replica): a worker picked it up.
- `Defined the graph` (logger `rt.factory_timing`): the factory in `agent.py` built a graph's middleware, with its milliseconds (`middleware_ms`, `factory_ms`), `graph_name`, and the counts of `subagents` and `middleware`.
  Logged once per graph a process builds.
- `Slow graph load. Accessing graph 'open-swe' took …ms` (logger `langgraph_api.graph`, over 100ms): the whole graph access, the factory and MDA's compile of its definition.
  Only a process's first access of each graph compiles it.
- `HTTP Request: POST …/agent-api/<endpoint>` (logger `httpx2`): each call to the backend, with the middleware hook that made it in `langgraph_node`.

A prod agent run, before `Defined the graph` existed (times UTC):

```text
00:56:12.687  Created run
00:56:12.706  Dequeued run for background worker
00:56:12.709  Starting background run            run_queue_ms=62
00:56:13.092  POST /agent-api/catalog            factory: catalog fetched
00:56:16.421  Slow graph load … took 3710ms      graph access began at 00:56:12.711
00:56:26.130  POST /agent-api/prepare            BackendRunMiddleware.before_agent; nothing logged in between
00:56:27.114  POST /agent-api/skills
00:56:27.327  POST /agent-api/inbox
00:56:27.644  POST /agent-api/before_model
00:56:28.808  POST /agent-api/browser            mda-browser.before_agent
00:56:29.527  POST gateway …/responses           first model call
```
