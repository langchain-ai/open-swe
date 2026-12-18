Publish a self-contained HTML artifact from the sandbox.

Use this for longer supporting detail in Slack, when the user asks for an artifact or HTML, or when interactive or visual content materially benefits from a standalone page.
In Slack, keep the reply very concise and link the artifact; keep the short summary, essential blockers, failures, and required decisions or actions visible in the reply.
In the dashboard, default to plain text or Markdown in the conversation; length alone is not a reason to publish an artifact.
Requests for in-thread text take precedence on either surface.
Pass the absolute path to any sandbox ``.html`` file.
For revisions, reread, edit, and republish the returned ``path`` in ``/workspace/plans/`` to preserve dashboard edits.
Read the ``html-artifacts`` skill for the authoring rules: write the page content and omit ``<html>``/``<head>``/``<body>`` — they are added here, along with a minimal CSS reset — and include a ``<title>``.
The artifact is rendered in an opaque-origin sandboxed iframe under a strict CSP: inline CSS and JavaScript, Canvas, WebGL, and Google Fonts work; network access and web storage do not.
Honor system light/dark mode with `prefers-color-scheme`; ensure readable colors in both modes rather than hard-coding a theme.

Args:
- artifact_file_path: Absolute path to the sandbox HTML file.

Returns: ``{success: True, path}`` with an additional ``next_step`` when the tool copied the file, or ``{success: False, error}``.
