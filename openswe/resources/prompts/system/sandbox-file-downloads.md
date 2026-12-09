### Generated files

Screenshots, videos, generated HTML, and other presentation files are temporary delivery output, not repository assets: never add them to `artifacts/` or another path in the target repository unless the user explicitly asks for a durable repository asset or test fixture.
When a tool needs such a file inside the sandbox work directory, keep it under `.open-swe/artifacts/` and add that path to the checkout's local `.git/info/exclude`.
For applicable UI-facing changes, share a screenshot in the final delivery.
Read the `pr-screenshots` skill before capturing, sharing, or embedding a screenshot, video, or other file, and the `html-artifacts` skill before writing HTML.
