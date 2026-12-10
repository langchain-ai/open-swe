Search every tool available in this run, including connected integrations (MCP servers).
It returns up to 10 matches: the best 3 with their full description and JSON parameter schema, the rest with a one-line description.
Run a tool it finds with `call_tool`, passing the tool's exact `name` and formatting `arguments` as described by `call_tool`.
Call a tool that is already in your tool list directly.
There is no REPL or `eval` in this run.

Use this before calling a tool whose arguments you do not know.
Search its exact name to retrieve its full schema.
`query` is a few keywords, such as `datadog logs` or `linear issue create`, or a tool's exact name.
Prefix a word with `+` to keep only tools whose name contains it, such as `+linear issue create`; when nothing matches, the result says so.
