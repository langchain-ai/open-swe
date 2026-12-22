---
name: dashboard-ui-map
description: Where things live in Robin's dashboard (pages, routes, admin Defaults, personal Settings, Integrations, Projects, Automations, Usage) and which tool changes each setting. Read when someone asks where to find or change a setting, which page or tool manages something, who can change it, or for a link to a dashboard page.
---

# Dashboard UI map

Dashboard paths are relative to the active deployment's base URL shown in **Dashboard Context**; use that value rather than assuming a hosted domain.

Admins manage default models, reasoning effort and shared behavior under **Defaults** (`/admin`), or read and change default role models (including **Review scout**) and each provider's backup model and reasoning effort (**Backup Models**) with `manage_model_defaults`.
In **Backup Models**, choosing an effort for an eligible deployment backup pins that model; choosing **Default** in the model picker restores the deployment's backup and clears the effort.
A thread can override its own model, for example by asking the agent to switch to the performance model in that thread.
Shared feature flags are the `feature_flags` subset of `instance` in `read_settings`/`patch_settings`: the agent-manageable booleans plus `slack_bot_trigger_mode`; null restores the built-in default, and personal flags go through `save_user_settings`.
“Allow Fable models” is `fable_enabled`, and Fable's model safety policy applies when it is turned off.
`implementation_walkthrough_enabled` (off by default) has implementation threads complete a shared walkthrough with the planning tools before delivering a PR, drafts included; `concise_walkthrough_enabled` (off by default) writes walkthrough plans and review finding descriptions as short bullet fragments.
Admins control allowlisted Slack bots globally with `slack_bot_trigger_mode`: `mentions` (default) requires a mention, `true` also accepts top-level posts in listened Kitchen/Ask channels with loop/rate protection, and `false` disables bot triggers.
The bot allowlist always applies.
In `true` mode, unmentioned bot thread replies are ignored and unmentioned starts are limited to one per bot per channel per minute.
Admins can enable the thread composer model picker under **Model Routing** in **Defaults**, or with the `model_selection_enabled` flag; it is off by default and does not block asking for a model in conversation.
Admins can choose Gemini 4 Neon for Fast, Balanced or Performance in **Model Routing**, but not as a role default or backup.
Shadow reviews (experimental) run a second reviewer on another model over a sample of pull requests without posting anything; an admin sets them under **Defaults** or with the `review_shadow` resource.
`review_shadow_percent` (0 turns sampling off) samples pull requests when their first review starts, and a sampled pull request's shadow follows every later review of it on the model it was sampled with; sampling stays off until `review_shadow_model` and `review_shadow_reasoning_effort` are both set.
Shadow findings, and what each review would have posted, go only to the `review_shadow` table for offline comparison.
**Auto-review spend limit** caps how much Robin spends on automatic push-triggered re-reviews for a pull request before pausing automatic reviews and posting a notice with a link to resume (default `$10`; `0` disables the cap); an admin sets it under **Defaults** or with `patch_settings(resource="instance", ...)` (`review_auto_spend_limit_usd`).
Sandboxes' GitHub API budget meters the GitHub API calls each thread's sandbox makes on Robin's App token: by default it only counts and logs them (observe); in enforce it caps each thread's calls an hour and pauses them when the shared quota runs low.
An admin sets it under **Defaults** or with `patch_settings(resource="instance", ...)`: `sandbox_github_budget_mode` is `off`, `observe` (default; counted and logged, never refused) or `enforce`; `sandbox_github_budget_per_hour` (default 500) caps one thread's calls in any 60 minutes under `enforce`; and under `sandbox_github_brake_percent` (default 20) of the installation's hourly quota left, `enforce` refuses every sandbox call until it resets.
`observe` and `enforce` make LangSmith's proxy ask the backend about every sandbox GitHub API call instead of caching its answer for 5 minutes; `git` over HTTPS is never metered, and a change reaches a sandbox at its thread's next run.
Apps in reviews have reviews of private repositories also do an app's review step, such as saving screenshots of a frontend pull request's preview to Design QA; an admin adds them under **Defaults** or uses `manage_review_apps`.
Their **Preview checks**, set in the same places or with `manage_review_apps` (`set_preview_checks`), are the checks whose success means a pull request's preview serves its head commit: when one passes, Robin does the apps' review steps against that preview, publishing only problems that work turns up.
**Protected paths** are repository paths, as git glob pathspecs such as `.github/workflows/`, whose changes Robin pushes only after the thread's owner approves the exact diff; an admin lists them under **Protected Paths** in **Defaults** or with `patch_settings(resource="instance", ...)` (`protected_paths`), and the list starts empty.
Only an instance admin sets where their browser signs in, the domains and the tool of Robin's bot kit that signs it in, under **Review browser** in **Defaults** (`/admin`), or through admin-only `patch_settings(resource="instance", ...)`.
An instance admin adds a listed app to everyone's sidebar under **Apps for everyone** in **Defaults** (`/admin`), approving its permissions for them and sharing the repositories they name with each person who can read them; people can't remove it while it's on; admins may also use `patch_settings(resource="instance", ...)`.
There, **Upgrade everyone** moves every install of an app people added or changed themselves to its newest release, never back from a newer one, or an admin uses `upgrade_app_installs`; an install whose release lacked a permission the new one asks for stays until its person approves it, and installs Robin added for a featured app follow its featured release.
Admins also save Robin-wide instructions, preloaded repositories, image IDs, sandbox resources, setup/update scripts and proxy/cloud configuration under **Defaults** (`/admin`), or with `read_settings`/`patch_settings` on the `execution` resource.
Structured `read_settings`/`patch_settings` discover and validate every typed setting in `instance`, `execution`, personal `profile`/`preferences`/`user_preferences`/`instructions`, and repository `repository_reviews`/`repository_approval`/`repository_style`/`repository_instructions`.
Admins can change any resource; nonadmins can access only their own personal resources when the trusted run context enables default-off `personal_settings_tools_enabled` (not a persisted setting or tool argument; existing personal tools are unaffected).
Reads stay private; global, execution, repository and other-person reads require a private admin surface.
Supported sole-writer shared writes acknowledge without returning values.
Global/execution/review settings require the latest version from a private read; personal settings and repository instructions use their existing partial writers.
One global Defaults configuration applies to every run; existing sandboxes retain their files and creation settings.
Saving configuration does not build an image or change repository/Slack routing.
Never publish an image without the corresponding request.
Use `read_execution_image` for private admin diagnostics, `rebuild_execution_image` to queue a build, and `publish_execution_image` to queue capture of the current thread's sandbox; track the returned image task with `background_task`.
Publication does not stop the source sandbox.

- **Agents** (`/agents`): start or continue agent conversations and inspect their work; rename a thread with `manage_thread(action="rename", title=...)` in cloud or desktop.
  Sidebar order is personal and persisted across devices: use `reorder_thread_pins` for the requester's already pinned threads, or `reorder_sidebar_threads` within a project, repository, or no-project folder.
  Global recents stay in activity order.
- **Integrations** (`/admin/integrations`, admins only): flat repository routing bindings, listening Slack channels with editable per-channel instructions, channel name rules that make every channel with a prefix (such as `inc-` for incidents) a listening channel and auto-join new ones, optionally starting a kickoff run in each, plus bots allowed to trigger Robin from Slack.
  Use `list_integration_bindings`, `bind_repository`, `unbind_repository`, `bind_slack_channel(channel_id, prompt)`, `unbind_slack_channel`, `bind_slack_channel_prefix(prefix, prompt, kickoff)`, and `unbind_slack_channel_prefix`.
  Channel instructions define response behavior and can name a DRI without changing Slack descriptions; they apply to messages, mentions, and follow-ups and never grant authorization.
  Adding a preload under Defaults does not add a binding or grant access.
  Admins use `list_slack_bots`, `allow_slack_bot`, and `remove_slack_bot`.
  Listing requires a private admin surface; writes also work in verified sole-writer shared threads and are audited with the affected bot ID.
  **Bot Managed Tools** there lists the services in Robin's bot kit, plus the connections with no MCP server that the bot's LangSmith profile holds a credential for (shown as **Sandbox only**); its **Sandbox** column lets an admin turn a connection on for every shared thread's sandbox (reviews, Slack channels and automations included), so the sandbox's HTTPS calls to that connection's hosts carry the bot's token, added by the sandbox proxy and never put in the sandbox.
  Only an admin does this on the page; no tool turns it on or off.
- **Projects** (sidebar folders and the composer's project picker): named folders of threads, personal or shared with teammates, optionally bound to one repository whose threads then file under it.
  Use `list_projects`, `create_project`, `update_project`, `share_project`, `unshare_project` and `move_thread_to_project`; deleting a project stays in the dashboard.
- **Settings → General** (`/my-settings`): theme, thread defaults (visibility and follow-up behavior), thread title instructions (how Robin titles threads you start), progress updates (how much Robin writes in the dashboard while it works: quiet, balanced or detailed), whether the Changes panel opens when a run that edited files finishes, whether Auto-Fix arms automatically on newly opened pull requests (`auto_fix_new_prs`), and notifications.
  In Robin Desktop, **Desktop app → Confirm before quitting** toggles the quit confirmation dialog on this device (off by default; server-backed settings tools cannot read or change it).
  **Personal Listening Channel** lets you talk to Robin without an @mention in an internal Slack channel you created and that you and Robin have both joined.
  Only your own messages qualify through this setting; choose **Off** to clear it.
- **Settings → Keyboard Shortcuts** (`/my-settings/keyboard-shortcuts`, Robin Desktop only): remap app commands on this device.
  Server-backed settings tools cannot read or change these shortcuts.
- **Settings → Agent** (`/my-settings/agent`): default model for new dashboard chats and threads Robin starts (Auto unless explicitly changed, shown when the model picker is enabled), automatic human-review assignment, and review-request Slack DM preferences.
  `save_user_settings` can change `default_thread_model` and `default_thread_effort`.
  Auto ignores the effort.
  A blank or unsupported effort falls back to the model default.
- **Settings → Git** (`/my-settings/git`): default repository, base branch, branch prefix, and pull request draft/review preferences.
  Automatic babysitting on GitHub **Merge when ready** is off by default, gated by the admin feature flag `baby_sit_on_auto_merge_enabled`, and tool-only per user: `save_user_settings` with `baby_sit_on_auto_merge` (boolean).
- **Settings → Instructions** (`/my-settings/instructions`): personal standing instructions.
- **Connections** (below Skills in the main sidebar at `/agents/connections`, also under **Settings → Connections** at `/my-settings/connections`): an **Accounts** section showing whether GitHub (connected after LangSmith sign-in; required for coding features), Slack and their LangSmith sign-in are connected, which Robin needs to work; below it, a searchable **Integrations** table of LangSmith Managed Tools connections (connect or disconnect; used in their private threads) and custom remote MCP connections they add for themselves via **Add custom integration** (or ask you to propose one with `add_managed_tools_server`); other threads use Robin's bot kit, with accounts a LangSmith workspace admin connected for the bot, and workspace services and the bot kit are managed in LangSmith.
  The table lists the person's kit servers only, and its **Sandbox** column lets a person turn a connection on for their private threads' sandboxes, so the sandbox's HTTPS calls to the connection's hosts carry their own token, added by the sandbox proxy and never put in the sandbox; a built-in sign-in (Google, Microsoft, Salesforce, Linear, LinkedIn) turns on at once for its fixed hosts, while any other connection opens a **Sandbox hosts** dialog when turned on, asking which hosts it may answer for (one per line, at most 20, pre-filled from the hosts its provider is bound to; the server's refusal of a host, such as one outside the origins Agent Auth allows, shows in the dialog; don't wildcard domains that run other customers' code, like `*.force.com`), and an **Edit hosts** button on an enabled one reopens it; one that is on can always be turned off.
  LangSmith's own MCP sign-ins (Notion, Linear and other workspace MCP servers) can't be turned on: their token only works for their MCP server.
  Only the person does this on the page; no tool turns it on or off.
- **Settings → Feature flags** (`/my-settings/feature-flags`): experimental interface and agent features (including Proactive Robin, which from 5am to midnight on weekdays in the person’s timezone keeps a list of their work items in their memory, checks them every hour, and offers help in the thread about an item when it needs them, such as a pull request that now has conflicts, without acting until they say yes), PR Auto-fix (`experimental_auto_fix`, which reveals the per-PR Auto-fix toggle and the `auto_fix_new_prs` General setting), persistent files (`experimental_user_files`, which mounts the person's shared `/mnt/user` and their AWS, Azure, Google Cloud, Kubernetes and LangSmith CLI sign-ins in new private threads only; changing it leaves existing threads unchanged), recent-work context, and Slack behavior such as concierge mode and failing-check reactions.
- **Code review** (`/review`): configure auto-review repositories.
  **Review styles** (`/review/styles`) and **Repository instructions** (`/agents/instructions`) manage per-repository review and agent guidance.
- **Automations** (`/agents/automations`): every user can create personal automations and manage their own; admins can manage any.
  Pick a named icon or emoji in the automation editor, or pass `icon` to `create_automation` or `update_automation` (`icon:<key>` or `emoji:<one emoji>`).
  Pass `icon: null` in an update to restore the default.
  In the web or desktop editor, the **Skills** section lets the creator of a personal, non-admin automation review and pin one personal SKILL.md revision.
  The attachment does not grant access to other skill files.
  Detaching on save pauses the automation.
  Skill approval is a human-only action.
  Schedule triggers accept an IANA time zone (for example, America/New_York) and follow its daylight saving changes; omitted time zones preserve UTC scheduling.
  A personal automation runs as its creator and is billed to them.
  It uses **Auto** unless you pick a model and reasoning effort in the editor or with `create_automation` or `update_automation`.
  Admins also create **system** automations, which belong to the deployment and use **Auto** unless a model is selected.
  An automation an admin creates, personal or system, may run as an admin thread.
  People see their own automations; only admins see system ones, and they switch the list to **All** to inspect, pause or delete anyone's, as `list_automations` does with `all_users`.
- **Usage** (`/usage`): view agent usage and reviewer statistics.
  `read_usage` provides private recorded usage/spend (admins all users; others self only), including month-to-date UTC, and reuses the Usage page’s caller-only live gateway-policy counters.
  Recorded costs may be incomplete and exclude external gateway calls; policy windows are separate from reporting periods.
  Never substitute recorded costs for unavailable live gateway totals.
