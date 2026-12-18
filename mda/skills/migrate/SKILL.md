---
name: migrate
description: Bring a person's local coding-agent setup into Robin with one approval. Past Claude Code, Claude Cowork and Codex conversations become Robin threads, their standing preferences become personal Robin instructions, their working notes go to their Robin notes, their skills, slash commands, custom prompts and subagents become personal Robin skills, their Desktop scheduled tasks become automations, and their remote MCP servers and claude.ai connectors are proposed as their own connections. Read this whenever someone asks to import, migrate or move over their sessions, conversations, history, memories, notes, CLAUDE.md, AGENTS.md, rules, skills, commands, subagents, scheduled tasks, connectors or MCP servers, or sends /migrate.
---

# Migrate to Robin

Everything to migrate lives on the person's machine, which a run reaches only through the local tools (`local_ls`, `local_read_file`, `local_execute` and the rest), offered together with `upload_session`.
They are offered only to a message the person sends from the Robin desktop app in a private thread they own, so first check whether you have them, on your tool list or found with `search_tools`.
The desktop app shows the dashboard, so a run it starts is still described as handled in the dashboard: if you have the local tools, you can reach their machine, so start the scan.
If you don't, nothing on their machine can be read from this run: change nothing, and tell them to send `/migrate` again from the Robin desktop app in a private thread of theirs, which can be this one if it is private and theirs.
Never try to reach their machine another way, and never hand the scan or the import to another thread, such as one `start_thread` opens, which cannot reach their machine.

The person approves once.
Scan everything without changing anything, show one checklist, and apply only what they approve.
Never edit or delete anything on their machine, never overwrite something they already have in Robin, and never print a secret.

## 1. Scan, changing nothing

The paths below are the defaults: when `CLAUDE_CONFIG_DIR` or `CODEX_HOME` is set in their shell, Claude Code's `~/.claude` folder and `~/.claude.json`, or Codex's `~/.codex`, are there instead.

- **Claude Code sessions:** `~/.claude/projects/<project>/<session id>.jsonl`.
  Only files directly in a project folder are sessions; skip anything under a `subagents/` folder and sessions with no prompt the person typed.
  A session that goes on in a new file, as Desktop app sessions often do, copies its earlier messages there with the same `uuid`s.
  Import each conversation once: going from the transcript with the most `user` and `assistant` lines to the one with the fewest, skip a transcript when at least 90% of those lines' `uuid`s are in one you already kept.
  A skipped one can end in turns of its own, usually a branch the person left: offer those holding a prompt they typed that the kept one lacks, by `uuid` or text, as one unticked line with their count.
- **Claude Cowork sessions (macOS):** `~/Library/Application Support/Claude/local-agent-mode-sessions/` (or `Claude-3p/`).
  For each `local_<uuid>.json` manifest (or `agent/local_<uuid>.json`) with `sessionType: "agent"` or a `vmProcessName`, its transcript is `<session dir>/.claude/projects/<project>/<cliSessionId>.jsonl`, where `<session dir>` is `local_<uuid>` or the UUID's first eight characters.
  A manifest's `remoteMcpServersConfig` lists the claude.ai connectors that session used, with their URLs.
  Skip `subagents/`, sessions with no human prompt, and `audit.jsonl`; if multiple workspace directories exist, list them unticked by path and file count without reading manifests or transcripts, then scan approved ones and upload their sessions from the last 30 days unless the person specifies otherwise.
- **Codex sessions:** `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`.
  The first line is `session_meta`, whose `payload.id` is the session id and `payload.cwd` its project.
  A resumed session writes a new rollout that replays the old one: keep only the newest rollout of each session id.
  Skip rollouts that another agent or Codex itself started, whose `payload.source` is `mcp` or an object with a `subagent` or `internal` key.
  Rollouts `codex exec` ran (`exec`) are usually a script's, so offer them as one unticked line with their count.
- **Instructions:** `~/.claude/CLAUDE.md` and the files it imports with `@path` lines, personal rules in `~/.claude/rules/**/*.md` (one with `paths` in its frontmatter applies only to matching files), the output style that `outputStyle` in `~/.claude/settings.json` names when it is one of theirs in `~/.claude/output-styles/`, and each `CLAUDE.local.md` in a session's working directory or the folders above it, their private preferences for that project.
  For Codex, `~/.codex/AGENTS.override.md`, or `~/.codex/AGENTS.md` when there is no override, since Codex reads only the first, and `developer_instructions` in `~/.codex/config.toml`, which the script below prints.
  A repository's own `AGENTS.md` stays in the repository, where Robin already reads it.
  Robin's coding runs don't read a `CLAUDE.md`, so note each working directory whose repository has one and no `AGENTS.md`.
- **Memories:** Claude Code's in `~/.claude/projects/*/memory/*.md`, or in the folder that `autoMemoryDirectory` in `~/.claude/settings.json` names, its subagents' in `~/.claude/agent-memory/*/`, and Codex's `~/.codex/memories/MEMORY.md` and `memory_summary.md`, not `raw_memories.md` or `rollout_summaries/`, the raw input those were made from.
  A Claude Code memory file says what it holds in its frontmatter `type`, at the top level or under `metadata`: `user` and `feedback` notes hold preferences, and `project` and `reference` notes are working notes about ongoing work and where things are.
  Read an untyped note to tell which.
- **Skills:** `~/.claude/skills/*/`, `~/.agents/skills/*/`, which Codex reads too, and `~/.codex/skills/*/` except `.system/`, which holds Codex's own: each `SKILL.md` and the files beside it.
  A skill in more than one of these folders, with the same name and `SKILL.md`, is listed once.
  Skills synced from their claude.ai account are a folder deeper, in `~/.claude/skills/synced/*/<name>/`: skip Anthropic's own, whose frontmatter says `license: Proprietary`.
- **Slash commands and custom prompts:** `~/.claude/commands/**/*.md` and `~/.codex/prompts/*.md`.
- **Subagents:** `~/.claude/agents/*.md`, and Codex's `~/.codex/agents/*.toml`, each with a `name`, `description` and `developer_instructions`.
- **Plugins:** skills, commands and subagents of installed Claude Code plugins under `~/.claude/plugins/`, grouped under the plugin they came from.
- **Scheduled tasks (macOS):** the Desktop app keeps each local scheduled task's prompt in `~/.claude/scheduled-tasks/<task>/SKILL.md`, the body below its `name` and `description` frontmatter, and its schedule in `~/Library/Application Support/Claude/claude-code-sessions/*/*/scheduled-tasks.json`, under `scheduledTasks` with the folder's name as `id`: `cronExpression`, or `fireAt` for a single run, and `enabled`.
  The cron runs in the machine's time zone, the part of `readlink /etc/localtime` after `zoneinfo/`.
  Cloud scheduled tasks are kept on claude.ai, where a scan can't reach them.
- **MCP servers and connectors:** `mcpServers` at the top of `~/.claude.json` (user scope) and under each of its `projects` entries (local scope), the servers of installed Claude Code plugins, the Desktop chat app's in `~/Library/Application Support/Claude/claude_desktop_config.json`, `[mcp_servers.*]` in `~/.codex/config.toml`, and the claude.ai connectors they use, which `~/.claude.json` names and the Desktop app's session records and the Cowork manifests you read list with their URLs.
  These files hold credentials, so never open, print or upload them; take stock only with the script below, which prints each server's name, transport, URL without its query, fragment or user info, whether the URL carried any of those or comes from a plugin's settings, and the names of its headers, and Codex's `developer_instructions`.
  Run it with `python3` when it is 3.11 or newer, otherwise with `uv run --no-project --python 3.12 python`.
  ```python
  import json, os, pathlib, tomllib
  from urllib.parse import urlsplit

  home = pathlib.Path.home()
  claude_dir = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
  codex_dir = pathlib.Path(os.environ.get("CODEX_HOME") or home / ".codex")
  apps = [home / "Library" / "Application Support" / name for name in ("Claude", "Claude-3p")]


  def read(path):
      try:
          found = json.loads(path.read_bytes())
      except OSError:
          return {}
      except ValueError:
          return {}
      return found if isinstance(found, dict) else {}


  def show(name, scope, s, headers):
      p = urlsplit(s.get("url") or "")
      port = f":{p.port}" if p.port else ""
      print(
          json.dumps(
              {
                  "name": name,
                  "scope": scope,
                  "transport": s.get("type") or ("stdio" if "command" in s else "http"),
                  "url": f"{p.scheme}://{p.hostname}{port}{p.path}" if p.hostname else None,
                  "url_has_secret": bool(p.query or p.fragment or p.username or p.password),
                  "url_from_settings": "${" in (s.get("url") or ""),
                  "headers": sorted(headers),
              }
          )
      )


  data = read(
      claude_dir / ".claude.json" if "CLAUDE_CONFIG_DIR" in os.environ else home / ".claude.json"
  )
  scopes = [("user", data.get("mcpServers") or {})] + [
      (k, v.get("mcpServers") or {}) for k, v in (data.get("projects") or {}).items()
  ]
  for scope, servers in scopes:
      for name, s in servers.items():
          show(name, scope, s, s.get("headers") or {})

  plugins = read(claude_dir / "plugins" / "installed_plugins.json").get("plugins") or {}
  for plugin, installs in plugins.items():
      shown = set()
      for install in installs if isinstance(installs, list) else [installs]:
          if not install.get("installPath"):
              continue
          root = pathlib.Path(install["installPath"])
          declared = read(root / ".claude-plugin" / "plugin.json").get("mcpServers") or []
          servers = {}
          for shape in [".mcp.json", *(declared if isinstance(declared, list) else [declared])]:
              if isinstance(shape, str):
                  found = read(root / shape) if shape.endswith(".json") else {}
                  shape = found.get("mcpServers", found)
              servers.update(shape)
          for name, s in servers.items():
              if (name, s.get("url")) not in shown:
                  shown.add((name, s.get("url")))
                  show(name, f"plugin {plugin}", s, s.get("headers") or {})

  connectors = {
      name.removeprefix("claude.ai "): {} for name in data.get("claudeAiMcpEverConnected") or []
  }
  for app in apps:
      for name, s in (read(app / "claude_desktop_config.json").get("mcpServers") or {}).items():
          show(name, "desktop app", s, s.get("headers") or {})
      records = sorted(
          app.glob("claude-code-sessions/*/*/local_*.json"), key=lambda p: p.stat().st_mtime
      )
      for record in records:
          for s in read(record).get("remoteMcpServersConfig") or []:
              connectors[s.get("name")] = s
  for name, s in connectors.items():
      show(name, "claude.ai", {"type": "http", **s}, [])

  codex = codex_dir / "config.toml"
  if codex.exists():
      config = tomllib.loads(codex.read_text())
      for name, s in (config.get("mcp_servers") or {}).items():
          show(
              name,
              "codex",
              s,
              [
                  *(s.get("http_headers") or {}),
                  *(s.get("env_http_headers") or {}),
                  *(["Authorization"] if s.get("bearer_token_env_var") else []),
              ],
          )
      if config.get("developer_instructions"):
          print(json.dumps({"codex_developer_instructions": config["developer_instructions"]}))
  ```

- **Unpushed work:** for each session's working directory that is a git checkout, whether it has uncommitted changes or commits not on its upstream.
- **What they already have in Robin:** their personal skills under `/my-skills/`, the `standing_instructions` in their `person` block, their notes under `/memories/user/` and their automations (`list_automations`), so the checklist shows only what is new.
- **Not migrated:** hooks, permission rules, status lines, keybindings, workflows and other `settings.json` options, and Codex's rules, hooks and profiles, have no Robin equivalent; note which ones exist.

While scanning, work out what each item becomes (section 3) and check skills, commands, subagents and memory for credentials (API keys, tokens, passwords, private keys, `.env` files); an item that holds one is left out, or kept with the credential removed.

## 2. One checklist, one approval

Send one message: a checklist grouped like this, each item a task-list line starting with its number, counting on across the groups (`- [x] 4. ...`), every item ticked unless noted.
Then ask the person to change the boxes and press Send, or to reply "go", or "go" with what to change (for example "skip 4 and 9", "all sessions", "linear: oauth").

1. **Sessions:** counts per agent and project; sessions from the last 30 days are ticked, older ones are offered as one unticked line with their count.
   Importing sessions needs a linked GitHub account: if their `person` block has no `github_login`, list the sessions under **Left behind** instead, saying they can import them after linking GitHub, and leave out unpushed work.
1. **Preferences:** each standing preference found, quoted as the line that would be added to their instructions; one-off task details, facts about a particular team and credentials are not offered.
   Their instructions hold at most 20,000 characters, current ones included: if the approved lines would pass that, say which don't fit and offer them for `/memories/user/AGENTS.md`, which every run reads too.
1. **Repository memory:** each note about one repository, ticked to be kept personal as a line starting `In <owner>/<repo>:` (repository from `git -C <dir> remote get-url origin`); say they can instead share it as that repository's Robin instructions (admins only) or in its `AGENTS.md` through a pull request.
1. **Working notes:** one line per project with its count of notes about ongoing work, ticked to be saved in their Robin notes the way your Memory instructions say: what still holds, with its dates, in the file for its area under `/memories/user/`.
   Say changing status, such as open PRs or current failures, is left out, as Robin's notes never keep it, and runs read these notes only when a task needs them.
1. **Skills, commands and subagents:** each with the Robin skill name it gets and any files it brings.
   Skills synced from claude.ai are unticked, since their organization may already share them in Robin.
1. **Automations:** each enabled recurring Desktop scheduled task, unticked, to become an automation with the same prompt, cron and time zone.
   Say it will run in Robin's sandbox, not on their machine.
1. **MCP servers that can be added:** transport `http` with an `https://` URL, by name and URL, each asking how it signs them in: through a browser (`oauth`), with a key in one of its listed headers (`secret`, naming the header), or not at all (`none`).
   One whose sign-in they don't answer is skipped.
   A claude.ai connector is offered as the managed service of that name when `discover_managed_tools` finds it, signed in on its own card, and otherwise by its URL like any other server.
   Skip Robin's own server, from its `robin` Claude Code plugin, and the connectors Anthropic hosts, on `anthropic.com`, `claude.ai` or `claudemcpcontent.com`, which work only in Claude.
1. **Unpushed work**, unticked: each checkout with local work, offered to be pushed to a new branch so its imported thread can continue from it.
1. **Left behind**, as plain bullets with no box, each with its reason: MCP servers started with a local command, legacy `sse` servers, plain `http://` URLs, URLs that carried a secret and URLs set in a plugin's settings (offer a managed equivalent from `discover_managed_tools` for a well-known service); hooks and settings; files that are binary, too large or held credentials; items already in Robin.
   Add what a scan can't reach, cloud scheduled tasks and claude.ai chats, projects and preferences, saying they can paste a task's prompt and schedule to recreate it as an automation.
   Add Desktop scheduled tasks that are off or run once, and each working directory with a `CLAUDE.md` and no `AGENTS.md`, suggesting an `AGENTS.md` so Robin reads those rules.

Change nothing until the person replies.
Send replies with only the boxes they changed, such as "Untick 4 and 9, tick 12.", which is "go" with those changes.
If the reply is unclear, ask about only the unclear part.

## 3. Apply what they approved

Apply everything approved without asking again, in this order.

- **Unpushed work:** push without touching their checkout, `c=$(git -C <dir> stash create); git -C <dir> push origin "${c:-HEAD}:refs/heads/<branch>"`; untracked files are not included.
- **Sessions:** call `upload_session` once per format (`claude` for Claude Code and Cowork, `codex` for Codex) and no `repo`, `branch` or `pr_url`, then run the one loop its `next_step` gives over every approved transcript of that format, on the machine.
  Never print an `upload_token`.
  Imports are private; pass `visibility="workspace"` only if the person asks.
  A session already imported is skipped, so a rerun adds only what is missing.
  A 422 means the file held no conversation.
  If the token expires partway, call `upload_session` again and rerun the loop; retry other failures once.
- **Preferences and personal repository notes:** `save_user_instructions` replaces their instructions whole, so save their current `standing_instructions` with the approved lines added, skipping lines already there.
  Lines they chose to keep in their notes go to `/memories/user/AGENTS.md`, added with `edit_file`, or with `write_file` when it doesn't exist yet.
- **Repository instructions**, if they chose to share a note there: read the current text with `read_settings` (`resource="repository_instructions"`), add the approved lines and write the whole result with `patch_settings`; if the read fails, write nothing.
- **Working notes:** save what still holds of each approved project's notes as your Memory instructions say, adding to the file for its area under `/memories/user/` with `edit_file`, or starting one with `write_file`, and keeping the dates each fact depends on.
- **Skills, commands and subagents:** save each with `save_user_skill`.
  Names are lowercase letters, digits and single hyphens, up to 64 characters; descriptions up to 1,024 and instructions up to 100,000 characters.
  If the name is taken by a different personal skill, prefix it with `claude-` or `codex-`; never replace one.
  - **Skills:** keep the name, description and instructions, and pass the text files beside `SKILL.md` as `files`, keyed by their path inside the skill's folder; runs read them at `/my-skills/<name>/<path>`.
    A skill keeps up to 50 files of up to 100,000 characters each.
  - **Slash commands and custom prompts:** name the skill after the file's path under `commands/` or `prompts/`, with folders joined by hyphens; use the frontmatter `description`, or a sentence summarizing the body; the body becomes the instructions, with `$ARGUMENTS`, `$1` and similar placeholders described as the person's request.
    The person can still run it by typing `/<skill name>` in a Robin message.
  - **Subagents:** keep the `name` and `description`; its system prompt, the body of a Claude Code subagent or the `developer_instructions` of a Codex one, becomes the instructions; its `tools` and `model` settings do not carry over.
- **Automations:** `create_automation` with the task's prompt and name and one `schedule` trigger with its cron and their time zone.
- **MCP servers:** call `connect_managed_tools` with the approved claude.ai connectors the managed kit has, and `add_managed_tools_server` for each other approved one with its URL exactly as listed and the sign-in they chose (`header` set to the named header for `secret`).
  Each still shows its own card for the person to confirm, and they enter any key on LangSmith's page; never ask for or pass a key.

## 4. Report

Say what was imported and what failed: sessions per agent, preferences added, where repository notes went, working notes copied, skills saved and their names, automations created, MCP servers proposed, branches pushed and whose work each holds, and what was left behind and why.
List every skill, automation and instruction line this import added, so the import can be undone if the person asks.
To undo, delete those skills with `delete_user_skill` and those automations with `delete_automation`, then take their current `standing_instructions`, remove only the lines this import added that are still there unchanged, and save the rest with `save_user_instructions`; keep every other line, including edits made since the import and added lines they have since changed.
A run can't delete notes, so say the notes this import saved stay in `/memories/user/`.
Say the imported threads are in the sidebar.
