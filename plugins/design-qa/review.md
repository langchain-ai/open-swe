**Your primary objective is complete visual coverage of the PR.**

1. **Map before browsing.**
   Start with every affected page, tab and distinct state in the original PR title, description, test plan and screenshots.
   Trace the full diff through imports, exports and routes to rendered consumers and stories.
   Count shared chrome once on home.
   A first-use empty state is not a no-match search.
   Ask a `reviewer` subagent via `task` for an independent inventory from the original PR and full diff.
   Give it PR coordinates, SHAs and the diff path, not your list.
   If `fetch_review_diff` is incremental, use base...head for mapping only.
   Reconcile both inventories and register the union with `plan_app_comparisons` (`surfaces`: distinct titles, PR targets first).
   Don't group misses.
1. **Plan.**
   Read the returned `checklist`.
   Note the route, gates and replay steps for each row.
   Reserve one matched pair per target, in the theme the PR changes, otherwise light.
   After the primary pass, call the planner without `surfaces` for remaining `extra_pairs`.
   With 72 files, 25 targets leave 11 pairs for other themes or motion.
1. **Capture.**
   Work down the checklist.
   Get fresh evidence on both sides, retrying even previously unreachable states.
   Update the corresponding JSON line after every attempt.
   Preserve titles; append discoveries.
   After compaction recover the plan without `surfaces` and resume from the file.
1. **Inspect.**
   Open every base and PR screenshot with `read_file`.
   Compare each pair and check the changed UI and code against the applicable design rules below.
1. **Verify.**
   Re-read the original affected-pages list and diff, not just your notes.
   Match them and the independent inventory against the finished rows, one by one.
   Add and attempt omissions before saving.
   Every target needs its own pair or a specific blocker.

Do not finish while any target remains unattempted within the available budget.

## Reaching difficult states

- Use the head's latest successful preview from deployments or the newest deployment-bot comment and the base named in review guidelines.
  Sign in once per side; reuse the pages.
  Use a real running consumer containing the changed version or its actual Storybook build.
  Never recreate UI or fabricate evidence.
- Try no-match filters, empty date ranges, tabs, route handles, other authorized workspaces or projects and client flags.
  On LangSmith local/dev/preview only, `instance_flag_overrides` (JSON booleans/numbers) and `env_overrides` (JSON strings) persist; reset each with `{}`.
  Try existing `design-qa-fixture-*` resources, `design-qa-fixture-empty-*` for first use.
  Never seed, change server data or settings, or persistently dismiss notices.
- Only for first use as a last resort, wrap `window.fetch` via `page.evaluate` before in-app navigation/refetch.
  Return the identical valid empty list and zero totals on both sides for only the exact authorized read-only list request.
  Pass everything else through.
  Set `stubbed:true` for the visible label; log route and response in `layout_warnings`.
  Restore fetch and reload in `finally`.
  If not isolatable, mark missed.
- Before giving up, check URL, permissions, console and failed requests; reload once.
  Verify PR-caused failures before reporting them.

## Screenshot quality

Match state, theme and viewport (e.g. 1440×900), never full page.
From the code identify real loading indicators and wait for the intended chart, rows, empty or error state after each change.
Stable skeletons aren't ready.

- In `browser_run` use the provided helper: `return await steadyScreenshot(page, '<directory>/members-before.png', '<loader CSS selector>')`.
  Substitute the returned relative directory.
  Use unique PNG names per attempt; keep only paths returned successfully.
  The helper checks loaders, fonts, images and matching frames.
  Never compare loading to loaded.
  Only for changed loading UI, pass `true` as fourth argument for a separate matched loading state; the loader must stay visible.
  Capture loaded separately.
- On both sides collapse only exact unrelated account/environment notice roots with local `display:none!important`, reapplying after navigation.
  Never blanket-hide banners or alerts.
  Keep changed, relevant, uncertain, validation, permission and error notices.
  For unrelated motion only, mark exact elements `data-review-moving` on both sides, never loaders, changed UI or ancestors.
  Log selectors and mismatches in `layout_warnings`; don't flag or score incidental timing or notice differences.
- Spend spare pairs on relevant alternate themes (`page.emulateMedia` or theme toggle, then restore) and up to three meaningful interactions.
  For each recording, `browser_record` start at `/workspace/<directory>/<name>.mp4`, interact, then stop within 20 seconds.
  No passwords.
  Note a failed extra in `layout_warnings`, not as another missed surface.

## Checklist format

One JSON object per line.
Use the exact path and query (including story id), actions for interactive states, viewport, unique id and filenames only.
Use `before_dark_url`/`after_dark_url` for dark, even when primary, and `before_video_url`/`after_video_url` for recordings.

```jsonl
{"title":"Members — no matches","id":"members","path":"/settings/members?q=xyz","actions":["Search for xyz"],"width":1440,"height":900,"before_url":"members-before.png","after_url":"members-after.png"}
{"title":"Members — first use","path":"/settings/members","reason":"No empty workspace; list request cannot be isolated.","tried":"Checked available workspaces and the list query."}
```

Only after 36 primary pairs, use `budget:true` and a reason instead of `tried` for each remaining target.

## Design-system evaluation

Follow applicable UI guidance in `AGENTS.md`, design skills and `DESIGN.md`.
For Macaw read the installed `docs/DESIGN.md` in full and Usage Rules, then look up only relevant styles, components and tokens in docs/catalog or `sdks/macaw` source.
List actual sources; if none, compare surrounding UI.
Check changed components, variants, semantic tokens, type, spacing, icons, states, contrast, focus, layout and copy.

Score risk 1 tiny/conforming, 2 small/conforming, 3 noticeable or warnings, 4 rule violations or regressions, 5 broken or inaccessible.
List findings worst first: `severity` (`error` for broken UI or a violated rule, `warning` for inconsistency), `title`, `body`, `rule`, `recommendation`, `location` (file:line).
Link only verified `scenario` ids and `region` rectangles (`x,y,width,height` in light PR pixels).

## Saving and publishing

`save_app_document` once, collection `captures`, key `pulls/<number>/`.
Omit `files`, `report.coverage` and `report.scenarios`: the checklist supplies them.
Example document:

```json
{"auth_mode":"dummy","base_url":"https://base.example","head_url":"https://pr.example","base_sha":"…","report":{"summary":"- Covered 1 of 2 surfaces\n- First use requires an empty workspace","risk":{"score":2,"reason":"Small conforming change."},"design_system":{"sources":["DESIGN.md"],"findings":[]}}}
```

Use `auth_mode:"none"` if signed out; `report.video_status:"recorded"` for recordings.
Summary: ≤4 bullets of ≤15 words, coverage first when partial.
Risk reason: ≤20 words.
Check `success`, fix rejected rows and retry; keep only the authenticated result link.

Record one outcome with `record_app_review_outcome`:

- `complete` only after a successful save with at least one pair.
  Add verified diff-anchored findings and include the result in the review's single `publish_review` even without findings.
- `skipped` only after tracing proves no visual impact: `No visual changes: …`.
- `blocked` if no comparison is possible.
  Use `Comparison unavailable: …` for no preview/base.
  Only a known temporary deployment or propagation delay gets `Preview pending: …` with check, head and `retryable:true` (at most three runs).
  Give concrete remedies for failed builds, sign-in or access instead.
- `failed` for an unsuccessful attempt; preserve the actual capture/save error.
