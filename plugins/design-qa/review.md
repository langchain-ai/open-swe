Design QA saves before/after screenshots of a pull request's frontend and checks every visual change against the repository's design system, as a design system engineer would.

## Outcome

Always record one with `record_app_review_outcome`:

- `skipped`: genuinely no visual changes after tracing the diff to rendered surfaces.
  Start the reason with `No visual changes:` and explain what makes the change nonvisual.
  A shared component, tab, token, style, or layout change is not nonvisual just because it has no page of its own.
- `blocked`: a visual change cannot be compared yet.
  For a preview known to be building or deploying, start the reason with `Preview pending:`; name the check and current head when known.
  Set `retryable: true` only when a known build/deployment or preview propagation is temporary; preview follow-up runs retry at most three times.
  Do not call a failed deployment pending or retry sign-in/permission failures automatically.
  When a preview is not deployed yet, say so, not that capture failed.
  For no supported preview or comparison base, start with `Comparison unavailable:` and identify the missing prerequisite; this is not evidence of no visual changes.
  For sign-in, permissions, failed builds, or other gates, give the concrete blocker and remedy.
- `failed`: an attempted capture or save failed; preserve the actual error.
- `complete`: only after saving at least one matched pair from the running UI.

## Steps

1. **Preview and base.**
   Use the head commit's latest successful preview (deployment records or the newest deployment-bot comment, never a guess) and the base the review guidelines name, signing in to both if needed.
1. **Design system.**
   Before looking at the change, read in full and list in `design_system.sources`:
   - every `DESIGN.md`, at the root and in the changed app, and the docs they link;
   - UI guidance in `AGENTS.md`;
   - design, UI or Macaw skills in `.agents/skills` or `.claude/skills`, and `macaw-design`;
   - the component library's docs and tokens, for Macaw `docs/*.md` and `dist/catalog.json` of `@langchain/macaw-components` and `@langchain/macaw-tokens`, else `langchain-ai/macaw-design-system` via `gh`.
1. **Check.**
   Hold every changed frontend line, then every screenshot, to the design system:
   - documented components, variants and sizes, not hand-rolled copies or style overrides;
   - semantic tokens for color, spacing, radius, type, shadow and motion, not raw hex, off-scale or arbitrary values;
   - icons, hover, focus-visible, disabled, loading, empty and error states, light and dark, contrast, layout patterns and copy.

   Judge only what the diff changes.
1. **Map every surface.**
   Before opening a browser, work out from the code everywhere the diff shows up; never settle for the pages you happen to find by clicking around.
   - For each changed component, hook, style, token or asset, find what imports it (`rg`), then what imports those, up to the routes, layouts and shared chrome (app header, top bar, sidebar, navigation, page shells) that render it.
     Read the router for each route's real path.
   - For shared libraries such as Macaw Tabs, inspect the changed component's source and stories, package exports, and consuming apps.
     Use an actual running consumer or the repository's Storybook preview, with the exact story id and query.
     A library file without an app route still has a visual surface.
   - If the deployed app does not include the changed package version, it cannot prove the library change; use the PR's actual Storybook/build or record the comparison as unavailable.
   - Note what gates each place: feature flags, permissions, plan or settings, data (a non-empty list, several data planes), viewport and route handles.
   - Add the places the PR's title and description say it targets; they come first.
   - List each distinct placement once, as `coverage.surfaces`: a component in the app header counts once, shot on the home page, not once per route.
     A placement in shared chrome is shot on the app's landing or home page.
1. **Reach each surface.**
   Find where its gates hold on both sides: switch to an organization, workspace or project that meets them, open the route handle's page, or turn a flag on with the app's own client-side override (its flag panel, `localStorage` or a query parameter) on both sides.
   On LangSmith's local, dev and preview deployments, override `/info` instance flags with the `instance_flag_overrides` query parameter, a JSON object of boolean or numeric values such as `{"org_dashboards_supported":true}`, and UI toggles such as `VITE_HOST_ENABLED` or `VITE_SELF_HOSTED_CLIO_ENABLED` with `env_overrides`, such as `{"VITE_HOST_ENABLED":"1"}`; both persist in `localStorage` until set to `{}`, and production and staging ignore them, so a surface they gate is missed when either side is one.
   Look for a `design-qa-fixture-*` workspace, project, dataset, experiment or dashboard before calling a surface unreachable for lack of data.
   Never change server data or settings to reach one, and never run a seed script yourself.
   Every surface you can't reach goes in `coverage.missed` with the gate that kept it hidden.
1. **Normalize unrelated banners.**
   Before capturing each state, inspect both pages for environment- or account-dependent notices: deprecation countdowns, maintenance or incident announcements, promotions, and quota or billing reminders.
   Trace each notice to its component and inputs, and check the diff and affected consumers before excluding it.
   Keep any banner the PR adds, removes or changes, including its conditions, data, shared styles or layout; also keep banners needed to exercise the state under review, such as validation, permission or error messages.
   For unrelated notices only, select their exact DOM roots from the inspected source and live DOM and apply browser-local `display: none !important` on both sides, collapsing their dedicated empty slot and spacing too without hiding surrounding content.
   A notice present on only one side is still excluded there; both pages must have the same banner-free content origin before comparison.
   Never blanket-hide `[role="banner"]`, `[role="alert"]`, every Banner component, or all text containing “deprecated”: these can include navigation, the changed UI or meaningful errors.
   Reapply the same exclusions after navigation or rerender and verify them in both themes before screenshots and recordings; do not click dismissals that can persist to the server or alter flags, API responses or server data to suppress notices.
   Record excluded notices and selectors in each scenario's `layout_warnings` so the capture discloses its normalization.
   Keep each layout warning to one short sentence about what changed or could not be matched.
   When relevance or safe removal is uncertain, keep the notice and record the mismatch in `layout_warnings`; do not turn unrelated notice content or its resulting page offset into a finding or higher risk score, and name any comparison it prevents in `coverage.missed`.
1. **Wait for loaded content.**
   From each chart/table's code, identify its loading indicator and positive ready state (rendered chart, rows, or a genuine empty/error state); wait for both sides to reach the same intended state before screenshots or recordings, after navigation, interactions and theme changes.
   Pass inspected loader selectors to `shoot` (or mark exact roots `data-design-qa-loading`); generic animation classes and status badges do not prove loading, nor stable pixels readiness.
   Never hide loaders, replace data, or compare loading against loaded content.
   On timeout, omit the pair/theme, explain it in `coverage.missed`, and record `blocked` if no matched pair remains; preserve genuine PR-caused failures as findings when verified.
   Only when the PR changes loading UI, capture a separate, explicitly labelled matched loading scenario with `shoot(name, '<loader-selector>', true)`, then capture the loaded state separately where reachable.
   Its intended loader must stay visible before and after every take; if it disappears, discard the attempt rather than accepting loaded frames.
1. **Shoot.**
   Shoot every surface on the map, the PR's targets first, then shared chrome, then the rest, up to fifteen; list any beyond that in `coverage.missed`.
   The save takes at most 72 files: four per surface shot in both themes, two per recording.
   For each, reach the same state on both sides at one viewport, such as 1440×900, and run `return await shoot('<id>-before')` (`-after` on the preview) to save `/workspace/design-qa/<id>-before.png`, never a full page.
   Sign in once per side and keep that page across `browser_run` calls: step through the base's surfaces and states in order, then the preview's, navigating within the signed-in session instead of rerunning a script from sign-in for each shot.
   Never fabricate screenshot evidence with hand-written HTML, recreated components, or painted mock images.
   If no real app or Storybook can run, record the blocker rather than substituting a mock.
   Shoot each dark too (`<id>-before-dark`, `-after-dark`) via `page.emulateMedia({ colorScheme: 'dark' })` or else the app's theme toggle, then switch back.
   Skip dark if a side lacks it, noting so in `layout_warnings`.
1. **Record.**
   For up to three states whose motion matters (a popover, menu or dialog opening, a hover, a transition), `browser_record` `start` with `path` `/workspace/design-qa/<id>-before.mp4` (`-after` on the preview), interact, wait a second, `stop`; under 20 seconds, no passwords.
1. **Compare** each pair with `read_file`, ignoring timing differences.
1. **Score risk** from 1 to 5, as Robin's code review does: 1 none or tiny and conforming, 2 small and conforming, 3 noticeable or with design system warnings, 4 violations or a visible regression, 5 broken or inaccessible.
1. **Save** once with `save_app_document`: collection `captures`, key `pulls/<number>/`, `files` mapping each file name to its path, and a document like this:

```json
{"status": "complete", "auth_mode": "dummy", "base_url": "https://base.example", "head_url": "https://pr-1.example", "base_sha": "…", "head_sha": "…",
 "report": {
  "summary": "- Members menu is a hand-rolled dropdown, not Macaw Select\n- Selected tab uses the accent background",
  "risk": {"score": 4, "reason": "A hand-rolled dropdown replaces Macaw's Select."},
  "video_status": "recorded",
  "coverage": {"surfaces": ["Settings page", "App header on home"],
   "missed": [{"title": "App header on home", "path": "/", "reason": "Shown only with the org_nav flag, which has no client-side override."}]},
  "design_system": {"sources": ["DESIGN.md", "macaw-design skill"],
   "findings": [{"severity": "error", "title": "Hand-rolled dropdown", "body": "A div with raw colors replaces the account selector.", "rule": "Macaw · Select", "recommendation": "Replace the custom trigger and menu with Macaw Select.", "location": "src/Members.tsx:42", "scenario": "settings", "region": {"x": 120, "y": 64, "width": 300, "height": 40}}]},
  "scenarios": [{"id": "settings", "title": "Settings page", "path": "/settings", "before_url": "settings-before.png", "after_url": "settings-after.png",
   "before_dark_url": "settings-before-dark.png", "after_dark_url": "settings-after-dark.png", "width": 1440, "height": 900,
   "actions": ["Open the account menu"], "before_video_url": "settings-before.mp4", "after_video_url": "settings-after.mp4"}]}}
```

- `summary`: at most four `- ` lines of 15 words or fewer, problems first; name any surface in `coverage.missed`.
- `coverage.surfaces`: every placement the map found, titled as its scenario is when shot; `coverage.missed`: each one without a scenario, with its `title`, `path` and the `reason` in one sentence.
- `risk.reason`: one sentence of 20 words or fewer.
- `findings`, worst first: `error` breaks a written rule or looks broken, such as a hand-rolled component, raw or off-scale value, missing focus, poor contrast, clipping or a broken theme; `warning` is only inconsistent.
  `body` explains, `rule` cites the standard, `recommendation` names the fix, and `location` is the diff's `file:line` if known.
  `scenario` is the comparison's exact `id`; `region` is the affected pixel rectangle (`x`, `y`, `width`, `height`) on its light PR screenshot.
  Omit unverified links or bounds.
  Empty `sources` means the repository has no design system, so check against the surrounding UI.
- Group evidence by scenario: each scenario must name the exact route and query (or Storybook iframe path and story id), the visible state, replay steps, and its actual base/PR screenshots.
  Use separate scenarios for materially different tab, menu, empty, error, or disabled states; do not dump unrelated screenshots into one scenario.
- `path` is the real browser path and query; for a modal, the parent route with the steps in `actions`.
  Name missing evidence in `coverage.missed`, never as proof of no visual changes.
- `auth_mode` is `dummy` if you signed in; names use letters, digits, `.`, `_`, `-`; ids are unique; `width` and `height` are the viewport; add `layout_warnings` when the sides can't match.

## Steady screenshots

Define `shoot` in each run that shoots; it waits for loading, freezes motion and shoots until two takes match:

```js
async function shoot(name, loaders = '[data-design-qa-loading]', loading = false) {
  const o = { path: `design-qa/${name}.png`, animations: 'disabled', style: '[data-design-qa-moving] { opacity: 0 !important }' }
  const ready = (wait = true) => page.evaluate(async ({ loaders, loading, wait }) => {
    const seen = (el) => { const b = el.getBoundingClientRect(); return el.checkVisibility() && b.width > 0 && b.height > 0 && b.right > 0 && b.left < innerWidth && b.bottom > 0 && b.top < innerHeight }
    for (const v of document.querySelectorAll('video')) { v.pause(); v.currentTime = 0 }
    const end = Date.now() + (wait ? 30_000 : 0)
    await document.fonts.ready
    do {
      const busy = [...document.querySelectorAll(loaders)].some(seen)
      if (loading && !busy) return false
      if (busy === loading && ![...document.images].some((img) => !img.complete && seen(img))) return true
      if (Date.now() >= end) return false
      await new Promise((done) => setTimeout(done, 250))
    } while (true)
  }, { loaders, loading, wait })
  let last
  for (let t = 0; t < 9; t++) {
    if (!await ready()) return { name, ready: false, steady: false }
    const next = await page.screenshot(o)
    if (!await ready(false)) return { name, ready: false, steady: false }
    if (last && next.length === last.length && next.every((b, i) => b === last[i])) return { name, ready: true, steady: true }
    last = next
    await page.waitForTimeout(500)
  }
  return { name, ready: true, steady: false }
}
```

Only attach a screenshot when `ready` and `steady` are both true; discard unstable attempts, including files a previous take wrote.
For unrelated motion only, inspect and mark exact elements on both sides `data-design-qa-moving`, record them in `layout_warnings`, then shoot again.
Never mark loaders, changed content or their ancestors to manufacture stability.
If the pair still cannot settle, list it in `coverage.missed`; reload and verify before attributing a persistent failure to the PR.

After saving, check `success` and keep the returned authenticated app `url`; never construct a screenshot bearer link for GitHub.
Record `complete`, then call `publish_review` once, even with no findings, so the existing review publication includes the verified Design QA result link.
If the capture shows a visual problem or design system violation, add its finding before publishing.
A link preserves the destination's installation, repository-sharing and GitHub access checks; it does not make screenshots public.
