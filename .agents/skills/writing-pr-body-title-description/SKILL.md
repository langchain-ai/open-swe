---
name: "writing-pr-body-title-description"
description: "Use when writing or editing a pull request title or body."
---

Keep PR titles and bodies concise; do not write essays.
Focus on bullet points, Mermaid diagrams, and useful code samples or snippets.
Do not include test-running or validation sections.
This repository is public.
Write for a reader who can't see internal repositories, Slack or Notion: say in plain words what a linked private PR or discussion does instead of relying on the link, and explain why Open SWE does something itself rather than only that it does.
Do not narrate intermediate PR details; describe the final squash-merge outcome.
Include a before/after table with uploaded images or videos only when it helps reviewers evaluate a meaningful visual change, such as layout, styling, or a new UI state.
Frontend code changes alone do not require screenshots; skip them for behavior-only fixes or incidental copy changes.
Do not build simulated screenshots solely to satisfy this guidance.
Default screenshots to dark mode; request or capture both light and dark mode only when the change affects theme-specific behavior or appearance, or the user explicitly requests both.
In GitHub PR descriptions, always embed screenshots using explicit HTML `<img>` tags with an explicit `width` (for example, `width="640"`), including inside before/after table cells; never use Markdown image syntax.
Preserve exact signed image URLs and follow the shared screenshot guidance for published-body, rendered-image, and anonymous GET verification.
For benchmarks, always include a before/after table.
For truly impressive changes, use a technical-blog style while remaining focused.
