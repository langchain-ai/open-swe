Update the authenticated requester's ordinary personal settings in a private dashboard thread or linked Slack DM.

Pass only the fields the user asked to change in `settings`; omitted fields stay unchanged.
No login, email, thread ID, or on-behalf-of identity is accepted.

Supported profile fields:
- `personal_listening_channel_id`: the ID of an internal Slack channel the requester created that both they and Robin have joined; `""` turns it off.
  Only the requester’s messages get personal listening there.
- `thread_title_instructions`: how Robin titles threads the user starts, such as a tag prefix like `research:` or `pr:`; at most 2,000 characters.
  An empty string restores Robin's default titles.
- `default_thread_effort`: a reasoning effort supported by the personal default model.
  Blank or unsupported for that model uses its default effort.
  Auto ignores this setting.
- `default_thread_model`: a selectable model ID for future dashboard chats and threads Robin spawns with `start_thread`, when model selection is enabled.
  An empty string restores Auto.
  This does not change existing threads.
- `progress_updates`: `quiet` (default), `balanced` or `detailed`; how much Robin writes in the dashboard while it works, before its answer.
- `default_repo`, `base_branch`, `branch_prefix`: repository/branch defaults; null clears them.
- `auto_fix_ci`: boolean preference.
- `baby_sit_on_auto_merge`: off by default (requires the global `baby_sit_on_auto_merge_enabled` feature flag).
  When the author enables GitHub Merge when ready on their own non-draft, same-repository private PR, allow Robin to watch in a private thread, rerun proven flaky jobs and update a clean stale branch from its base when necessary.
  GitHub controls merging.
  Only enable on explicit request.
- `auto_human_review_enabled`: allow automatic review picks (default true); false opts out, but people can still explicitly name the user as a reviewer.
- `review_request_dms_enabled`: Slack DMs when Robin picks, reminds, or releases the user as a reviewer (default true); false stops those DMs, but the GitHub review request is still sent.
- Server-backed personal flags exposed by `read_user_settings` may also be toggled by name; flags on the user account require an existing Robin user record.
  Browser-local Feature Flags tab visibility cannot be changed here.
- `review_draft_prs`: boolean overrides; null inherits the shared default.
- `draft_prs`: whether newly opened PRs are drafts; use true or false (null keeps the existing preference).

Supported dashboard preferences:
- `default_visibility`: `private` or `public`, for future threads only.
- `follow_up_behavior`: `queue` or `steer`.
  What a message sent while a run is live does: wait for the run to end, or steer the running agent.
- `auto_show_changes`: boolean (default true); whether a thread's Changes panel opens when a run that edited files finishes.
- `auto_fix_new_prs`: boolean (default false); whether Robin automatically enables Auto-Fix on newly opened pull requests.

`concierge_mode` (the user's Slack DM with Robin as one conversation) is read-only through agent tools.
Direct the user to the dashboard settings to enable or disable it; including it rejects the entire patch without saving any fields.

Only save explicitly requested personal changes.
If personal versus shared scope is unclear, ask first.
Use `save_user_instructions` for standing behavioral guidance and the existing personal skill tools for skills.
This tool cannot change credentials, account links, admin/shared settings, or browser-local appearance/notification preferences.
Defaults apply to future runs/threads; do not claim to have changed the current run's model or thread visibility.

Returns the requester login and the updated fields, or a validation/authorization error.
All fields are validated before saving; a storage failure may leave a partial save across the two settings records, so read back before retrying.
