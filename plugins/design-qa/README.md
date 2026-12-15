# Design QA

Design QA shows a pull request's frontend changes as before and after screenshots, beside Robin's code review.
It is an app on the web apps platform ([`docs/PLUGINS.md`](../../docs/PLUGINS.md)), built from this folder with `pnpm --filter openswe-plugin-design-qa build` into `bundle/index.html`, which you upload in **Settings → Apps**.
Add it from **Settings → Apps**; it asks for `storage`, where it keeps captures, `github:read`, to find and read pull requests, and `agent`, to ask the agent about a change.
The app itself uses only the generic app API.

## Inbox

The inbox lists open pull requests with a saved before-and-after capture in `langchain-ai/langchainplus`: **Requested from you** (GitHub's `review-requested`, which includes your teams) and **My PRs**.
**People** lists anyone's open pull requests: search the people Robin knows by name or GitHub handle and pick one; the tab's path names them (`/people/<login>`), so going back returns to them.
**Pinned** lists eligible pull requests you pinned from a card or a pull request's page, closed ones included; each card is read from GitHub.
Pins stay in your private storage until you unpin them, even while a card is hidden; older pins for other repositories stay saved but are not shown.
All tabs, including Pinned, list a pull request only once a capture marked complete saved at least one paired scenario, before counting, sorting and pagination: one never captured, queued or capturing, waiting for its preview, or whose captures failed or were blocked without a pair stays out.
To see why one has no capture, open it with **Open PR** or Robin's review link: its page shows the latest attempt's status, with details available on demand, with **Capture** or **Retry capture** to request one.
A pull request's latest saved pair stays on its card after a later attempt is queued, waits for its preview, is skipped, is blocked or fails, with that attempt's badge, and **Earlier commit** when the pair is of a commit before the pull request's head.
Each tab lists 10, 15 (the default), 20, 50 or 100 pull requests a page, sorted by recent updates, highest or lowest risk, most design system issues, or newest or oldest; Design QA keeps these choices for you in its private storage.
Pull requests with no risk score or design system check follow the rest when sorting by those.
When a newer Design QA release is out, a banner at the top offers to update; the web UI confirms it, asking about any new permissions, and reloads Design QA on the new release.
GitHub's search is read a page at a time: the first page's cards show as soon as it answers while the rest load, and until then the tab shows the list its last search found, kept in your private storage.
The filter and sorts cover every pull request loaded so far.
Langchainplus captures load beside the search, the other tabs' first page and your pins load in the background, and each pull request's current state on GitHub is read only for a card that has a capture or a pin, on the page shown and the next one, filling in its card as it answers.
The tab and page are part of the app's path (`/mine`, `/mine/2`, `/requested/3`), so going back from a pull request returns to them.
There is no repository picker in Design QA.
Before rolling out this release, feature it with `langchain-ai/langchainplus` as its repository so Robin can grant access to people who can already read it on GitHub.
Existing installs that already have that grant continue to work.
The approved review step also runs captures only for langchainplus.
It reads each repository's captures in one query rather than one per pull request, shows a capture a review saves within seconds without searching GitHub again, and searches again every five minutes and when you come back to the tab.

Switch between **Cards** and **List** without changing the filter, sort, or page.
Design QA remembers the layout with your private inbox preferences.
Cards show the first paired screenshot in the dashboard's theme when available; compact rows omit the screenshot.
Both layouts show the latest capture date, author (except on **My PRs**), and upfront badges for capture, risk, and design system status.
Click a violation or warning count to open the matching findings for that run.
Previews known to be deploying read **Preview pending**, not capture errors.
**Open PR** takes `owner/repo#number`, a GitHub pull request URL, or a bare number for langchainplus, and opens it when you press **Open PR** or Enter; pasting only fills the field.

Design QA counts what people do in it, by action name only (switching tabs, picking a person, opening a pull request, pinning, requesting a capture, switching theme or comparison, asking the agent, opening GitHub or Robin's PR view), with `analytics.track` in Robin's product analytics.

## Comparing

Each capture's scenarios render as cards offering **2-up**, **Swipe** and **Onion Skin** over the original screenshots, with synchronized zoom and pan.
The toolbar groups comparison modes with zoom controls: **Fit to view**, zoom out, and zoom in.
Fit is the minimum zoom.
Use **+**, **-**, or **0** on a focused pane to zoom or fit.
**Expand comparison** is at the right end of the toolbar.
Design QA remembers your comparison mode in private app preferences.
In the expanded view, use Left and Right to switch sides.
Drag or press Shift + Left/Right on a focused screenshot pane to pan horizontally.
Press Escape or click the screenshot to close.
A pane scrolls only when its screenshot is larger than it; otherwise the wheel scrolls the page.
A screenshot read again, as when a review writes a capture, keeps showing until its replacement decodes.
Original screenshot colors stay independent of the app's theme; no pixel tint is painted over them.
A scenario the review also shot in dark mode gets a **Light**/**Dark** switch on its card; it starts on the dashboard's theme, changes only that card, and its comparison, pixel change and **Ask about this change** use the pair shown.
Notes stay where the review placed them on the light screenshot, at the same viewport in both themes.
Each card shows the share of pixels that differ between its two screenshots, which the app measures in the page once both load (`PixelChange`); it is the extent of a change, not its severity.
Once every captured theme of a completed scenario compares below 0.1%, that scenario is omitted from scenario cards, counts and covers; an inbox entry with no remaining scenarios is hidden.
The inbox compares only the current page and waits for its initial comparisons before showing cards.
Its candidate counts, sorting and page boundaries use capture metadata before pixel filtering, so comparisons cannot move PRs between pages; a page can be empty without removing its navigation.
Saved media and comparison verdicts are reused when another capture changes.
While the dashboard stays open, Design QA stays mounted when you navigate away; inactive screenshot/video blobs are retained for five minutes and small pixel-comparison verdicts for thirty, so revisiting a PR avoids redundant downloads and comparisons without keeping large media indefinitely.
Capture writes still invalidate cached media and verdicts; a full reload or app update starts a new in-memory cache, while inbox snapshots and preferences remain in private app storage.
Exactly 0.1%, incomplete captures and comparisons that cannot be measured stay visible.
Saved capture documents are unchanged.
**Open GitHub** is the primary action on a PR, and **Open preview** opens the preview when a run has one.
The PR description stays available in a compact disclosure beside **Robin PR view**.
Capture retry and the review-run selector sit above the evidence.
**Before / After** leads with the saved comparisons.
Use the story links to jump to a numbered comparison.
Saved highlights stay visible on the screenshots by default.
**Review hints** opens their text, and **Hide highlights** turns off the boxes without changing the saved run.
**Agent Findings** shows the design system findings separately, including the rule, code location, recommended change, and affected comparison or highlighted area when recorded.
Older findings may have only an explanation or a scenario link.
Capture attempt status and comparison coverage stay in the comparison view.
Each card keeps replay steps and capture notes below the comparison.
**Capture Details** explains coverage gaps, including states without screenshots and surfaces the review could not reach.
An interaction state the review recorded, such as a popover opening, plays its base and PR recordings below its screenshots.
Production, Preview and Base links keep each scenario's route and open in a new tab.

**Ask about this change** opens the agent dock on the pull request's chat with the base and PR screenshots in the composer, labelled by side, and the scenario's route, replay steps and warnings shared with the agent.
Nothing is sent until you press Send.

## Capturing

Design QA captures through its [review step](../../docs/PLUGINS.md#review-steps): an instance admin adds it in **Defaults → Apps in reviews** (`/admin`), and reviews of private repositories then follow its approved release's instructions.
The manifest's review `paths` name the frontend files Design QA captures: components, styles, markup, images and fonts, but not tests, stories, type declarations or scripts.
A review of a pull request that changes none of them leaves Design QA out and records it as skipped without running anything, so docs, backend and test-only changes never reach a capture.
When it does change them, the review step's `triage` ([`triage.md`](triage.md)) has one cheap model call per commit read just those files' diff: a change that can't alter what renders, such as hooks, data plumbing, types, refactors, tests or logging, is recorded as skipped with `No visual changes: <reason>` without opening a browser, and anything else, a diff GitHub doesn't show in full, or a failed call, captures as before.
The review reserves `skipped` for genuinely nonvisual changes.
A missing preview/base is a blocked comparison, a known build in progress is **Preview pending**, and a failed build or sign-in keeps its concrete actionable error.
Shared library components are traced to running consumers or their real Storybook stories, not dismissed because they lack an app route; unavailable evidence is never replaced by fabricated screenshots.
When the diff changes what people see and a preview is up, the review works as a design system engineer: it reads the repository's `DESIGN.md` files, the UI guidance in its `AGENTS.md` files, its design system skills, and the docs and tokens of the component library the app uses (Macaw's from its installed package or `langchain-ai/macaw-design-system`), then checks every frontend line the diff changes against them: components, tokens, icons, states, themes, accessibility, layout patterns and copy.
It records each departure as an error or warning finding, scores the change's risk from 1 to 5, and keeps the recap to at most four points.
Before it opens a browser, it maps every surface the diff reaches from the code: it follows each changed component, hook, style and asset through its importers to the routes, layouts and shared chrome (headers, top bars, sidebars) that render it, notes what gates each one (feature flags, permissions, data), and puts the places the pull request's description targets first; a placement in shared chrome is shot once, on the app's home page.
It reaches gated surfaces by picking an organization or workspace where they show, or with the app's own client-side flag override, never by changing server data, and lists each surface it couldn't reach, with the gate that hid it, in **Capture Details** on the pull request's page.
It then signs its browser in, screenshots up to fifteen of those surfaces on the base and on the preview at one viewport size, in light mode and again in dark (switching the page with `prefers-color-scheme`, or the app's own theme setting when it ignores that, and leaving dark out when a side has none), records up to three interactions whose motion matters (a popover, menu or dialog opening, a hover, a transition) on both sides with its browser's recorder, looks at each pair, and saves one capture with `save_app_document`: a document under `pulls/<number>/` with the screenshots as attachments.
Before screenshots and recordings, the review removes unrelated environment- or account-dependent banners (such as deprecation countdowns, announcements, promotions and billing reminders) in its browser on both sides, including their empty layout space, and records the excluded notices and selectors in each scenario's layout warnings.
It keeps banners the PR adds, removes or changes, their affected conditions or layout, and validation, permission or error messages relevant to the state being reviewed; it never blanket-hides all banners or ARIA alerts.
Uncertain exclusions stay visible with a warning, not a finding or higher risk score for unrelated notice content or its page offset; any comparison they prevent is listed in **Capture Details**.
These instructions apply only to new captures after a release containing them is published and approved under **Defaults → Apps in reviews**; existing saved screenshots and pixel measurements are unchanged.
Each screenshot waits for the page to settle: fonts, images in view and loading indicators finish, CSS and web animations freeze, and it's taken again until two takes in a row match.
Charts and tables must reach the same intended ready state on both sides; the review identifies their actual loading and loaded selectors rather than treating network idle or stable skeleton pixels as readiness.
The screenshot helper checks for visible loaders before every take and returns without a usable screenshot if they persist for thirty seconds; timed-out or unstable pairs are omitted and listed in **Capture Details**, not compared against loaded content.
Loading states are captured only as separate matched scenarios when the PR changes loading UI; verified PR-caused loading failures remain reportable.
Unrelated motion, such as a carousel, can be hidden on both sides and named in a warning, but never loaders, changed content or their ancestors; the review doesn't note a difference that comes only from when a page rendered.
Once a capture is saved and marked complete, Robin's existing GitHub review publication includes an authenticated Design QA page link, even when the capture found no bugs.
The generic manifest `review.path` supplies its route; `save_app_document` returns the app URL only after a successful save, and publication verifies a current-run/current-head completed result and its stored document.
Previously published result markers prevent repeat links after a publication retry; no screenshot attachment or bearer URL is copied to GitHub.
Opening the link still requires an installation, repository sharing and the reader's GitHub access.
For implementation PRs, Robin's canonical pre-PR instructions organize screenshot evidence by named scenario and visible state, with the real route/story, replay steps, viewport/theme and matched Base/PR images, and reference an actual saved Design QA comparison when available.
A PR description does not claim a capture exists just because the app is installed.

Previews usually deploy after the review finishes, so name the check that passes once a preview is deployed under **Preview checks**; when it passes, Robin captures against that preview.
With a preview check named, a push's re-review leaves Design QA to that run entirely, and a review that ends while the preview check is still deploying records **Preview pending** rather than a failure; a failed or skipped deploy stays a failure you can retry.
A later run of that check on the same commit that is skipped or cancelled, as when editing or labelling the pull request starts the preview's workflow again, leaves the deploy standing.
Robin has no Design QA code of its own: the instructions, and the capture document they describe, are [`review.md`](review.md), which the build puts in the manifest.
Design QA fills in what a review leaves out: a capture's id and times come from its key and the store (`StoredCapture.read`).
A capture still unfinished 15 minutes after its last write reads as failed.
Robin keeps a PNG screenshot as a lossless WebP, in its PostgreSQL or, over 256 KiB, in [object storage](../../docs/INSTALLATION.md#object-storage) where it is set up.

## Evidence

Captures live in the app's own storage, shared per repository: one document per capture in the `captures` collection, under `pulls/<number>/<id>`, where `id` is a UUIDv7 so a pull request's captures read newest first by key.
A capture document holds its base and head SHAs, base and preview URLs, routes, status and report ([`src/lib/capture.ts`](src/lib/capture.ts)).
Its screenshots and recordings (H.264 MP4, 1280×800) are attachments of that document, named by each scenario's `*_url` fields, at most 8 MiB each, and deleted with it.
A pull request's captures are deleted when it closes, merged or not.
People using the app who shared the repository and can read it on GitHub read them.
The manifest marks `captures` `"write": "app"`, so no person can change or delete a capture or its files, from the app or straight over HTTP; only reviews write them, with no person as their author.

A capture is not proof that its preview serves that commit: build verification stays "unverified" until served-build attestation exists.

## Capture recovery and release

Capture and the compact refresh-icon **Retry capture** action request the globally approved app review through the host's job queue.
Retry is not offered while capture is queued/running or its current preview is known to be deploying.
After 90 minutes without a fresh preview outcome, its state needs refreshing and manual retry is available again; automatic preview watches are bounded.
A capture blocked only by a known deployment or preview propagation can explicitly request a bounded retry; the preview job starts at most three runs without needing a new webhook.
Missing permissions, a failed build and an unsupported preview remain actionable blockers, not automatic retries.
They require the installed app's `agent` and GitHub grants, repository access, a private open PR, and automatic reviews with a configured preview check.
The backend records outcomes separately from captures; blocked, failed and skipped attempts show their reasons.
Retry requests are limited to three per PR and app per hour.
An hourly recovery pass gives each known open reviewed PR one extra preview watch, including those whose original watch expired.
It does not renew that watch indefinitely and starts at most five recovery reviews per repository per hour.
Drafts follow the author's existing draft-review preference, falling back to the instance default.

Publishing and merging are separate steps.
Build version 0.8.0 from this directory, publish `bundle/index.html` as a new release of the existing app, update the installed app in Settings → Apps, and have an instance admin approve that same release globally under Defaults → Apps in reviews.
Reviews follow `review.md` and `paths` from the approved release only, so the design system check, recordings and the frontend-file filter start once that release is approved, and the filter once the backend that reads `paths` is deployed; an earlier backend ignores them.
The cheap triage starts once 0.8.0 is approved and the backend that reads `review.triage` is deployed; an earlier backend ignores it, and the inbox's saved-pair filter works on any backend.
Dark captures start once 0.5.0 is approved, and surface mapping and **Not captured** once 0.6.0 is; 0.6.0's review instructions exceed 8,000 characters, so publish it only once the backend that accepts up to 16,000 is deployed; the **People** tab needs a web UI and backend with `people.search` and `pulls.search`'s `author`, and fails to search on an earlier one; reading the inbox's search a page at a time and **Robin PR view** need a web UI and backend with the paged search and `nav.openReview`, and an earlier web UI reads every page at once.

The backend must support `review.path`, returned app result URLs, completed-result publication and retryable outcomes before approving a release that uses them.
Public repositories are deliberately ineligible for automated app captures, even if their Storybook preview is publicly readable; enabling them needs a separate browser trust-boundary design, not a prompt change.
For a component library, verify the exact deployed story id and package version; a screenshot of the PR's story is not a matched base/PR comparison or a saved Design QA capture.

Before capture, verify Preview checks names the actual deployment check, review guidelines identify a comparison base, and Review browser lists only the allowed review/base domains and an existing tool name from Robin's bot kit.
A legacy `connection/tool` sign-in setting is invalid in the current backend and must be corrected before saving settings.
Verify a current-head screenshot pair and its attachments from an actual run; a passing reviewer status alone is not capture evidence.
