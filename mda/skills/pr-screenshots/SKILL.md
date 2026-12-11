---
name: pr-screenshots
description: Share screenshots, videos, and other generated files, and put screenshot or video evidence in a pull request — tool choice, capture, embedding, Before/After comparisons, and published-URL checks. Read this before capturing, sharing, or embedding a screenshot or video.
---

# Screenshots and shared files

## Choosing a tool

Prefer `output_iframe` for HTML previews.
Use `create_sandbox_file_download_url` for images, videos, archives, or PDFs and set `content_disposition="inline"` with the appropriate `content_type` when the browser should preview the file; link or embed that URL in the final response or pull request.
When the user explicitly requests HTML in Slack, use `slack_attach_html`.
Never create download links for secrets or credentials.

## Capturing

Take a screenshot for applicable UI-facing changes and share it with the user in the final delivery without committing it.
Take screenshots with your `browser_*` tools: their browser opens your sandbox's servers at `http://localhost:<port>` and saves screenshots to your sandbox.
When the browser refuses a preview or other site, open the same page on your own dev server at `http://localhost:<port>` with the same tools; don't switch to another browser in the sandbox.
To capture several states or steps, keep one browser session open (the browser keeps its page between calls) and step through them, rather than rerunning a growing script from sign-in for each new screenshot.

## In a pull request

In GitHub PR descriptions, always embed screenshots with explicit HTML `<img>` tags and an explicit `width` (for example, `<img width="640" alt="Screenshot" src="EXACT_TOOL_URL">`), including inside Before/After table cells.
Do not use Markdown image syntax (`![alt](url)`) for PR screenshots.
GitHub does not play video from external URLs, so put a video in a PR description as a GIF in an `<img width="720">` tag, converted with `ffmpeg -i in.mp4 -filter_complex '[0:v]fps=12,scale=720:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse' -loop 0 out.gif`, and link the MP4 beneath it.

Default PR screenshots to dark mode.
Do not request or capture both light and dark mode unless the change affects theme-specific behavior or appearance, or the user explicitly requests both.

For PR comparison screenshots:
- Before opening the PR, organize evidence by named scenario and visible state, not an unlabelled screenshot gallery.
  For each scenario give its real route and query (or Storybook story id), viewport, theme, replay steps, and matched Base/PR pair.
  Use separate scenarios for materially different tab, menu, loading, empty, error, or disabled states; identify what remains unverified.
- When Design QA has a real saved comparison for this PR and head, include its authenticated app page link beside the evidence.
  Use the actual app URL returned by the capture tools or verified in the dashboard, never a guessed deployment or fabricated capture link.
  A Design QA link does not grant access: preserve the app's repository-sharing and GitHub checks, and never copy private app attachments into public bearer links just to make a PR image load.
  If capture is pending, unavailable, or not configured, state that explicitly instead of presenting a link as completed evidence.
- Capture before/after from the real running app, signed in as needed, showing the exact element the user reported, with matching viewport, theme, and data.
  Use a synthetic fixture only when the real app cannot run in the sandbox; then say so in the PR and your reply, and never present it as before/after proof of the fix.
- Capture changes that show in Robin's desktop app in its real Electron shell, following `open-swe/.agents/skills/desktop-screenshots/SKILL.md` in `langchain-ai/langchainplus`; a browser page with `window.openSweDesktop` stubbed is a mock.
- Sandbox captures render on Linux, with Inter standing in for the macOS system font and no window traffic lights; say so in the caption of desktop captures and of any capture where typography or window chrome matters.
- Label every image not captured from the real running app where it appears, not only in a footnote: start its heading, table header or caption with `⚠️` and name its source, such as `⚠️ After (mocked Storybook)` for a Storybook story with mocked data or copied markup, or `⚠️ After (simulated)` for a hand-built fixture or mockup, and put the same label in its `alt` text.
  Leave unlabelled only screenshots of the real running app.
- Compare the pair before publishing: the reported element must visibly change.
  If it does not, the screenshots do not show the fix; find out why instead of publishing them.
- Generate inline image download URLs with the correct MIME type, without an expiry unless requested.
  Keep the files available; a non-expiring URL does not make sandbox files permanent.
- Embed a Before/After image table.
  Use `gh pr edit --body-file` for updates, preserving the existing description and footer.
  Do not use `gh pr edit --attach`: sandbox proxy authentication does not support that upload path (`unsupported authentication type`).
- After creation or every screenshot edit, read the published PR back with `gh api repos/OWNER/REPO/pulls/NUMBER -H 'Accept: application/vnd.github.full+json'`.
  Check screenshot URLs parsed from `body` match the tool's returned `url` values; parse `body_html` with an HTML parser and also check the rendered screenshot `<img src>` URLs (including GitHub's proxy).
- GET those exact published and rendered URLs, following redirects without authorization headers, cookies, or a logged-in browser.
  Require HTTP 200 and the expected image MIME type, not an HTML login/error page; HEAD or checking only the original tool output is insufficient.
- If a check fails, reissue the URL, rebuild and publish the body, then repeat the read-back checks.
  Do not claim screenshots work until verified; report any remaining fetch/rendering blocker.
