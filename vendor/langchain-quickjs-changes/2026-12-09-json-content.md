# Hand code the dict or list a tool returned, not its JSON text

**Verdict: upstream as-is.** Any caller that runs a tool with a tool call gets a dict or list back as JSON text, and code cannot tell that text from text the tool returned itself.

**Changed:** `langchain_quickjs/_format.py`, `langchain_quickjs/_ptc.py`, `langchain_quickjs/__init__.py` (exports `JSON_CONTENT`).

## What

A `ToolMessage` whose `response_metadata` sets `JSON_CONTENT` carries JSON text that LangChain made of a dict or list the tool returned. `coerce_tool_output_for_ptc` parses that text, so the call resolves with the value. Content without the mark is handed over as it is, even when it looks like JSON.

An object or array a call resolves with also stringifies to its JSON text. Code written while results were strings, such as `JSON.parse(await tools.x(...))`, gets the same value and does not throw.

## Why

Robin's backend runs each tool with a tool call, and LangChain turns a dict or list result into JSON text. The prompt tells the model that results are JS values, so `(await tools.open_pull_request(...)).url` was `undefined` and the next call failed.

## Upstream

`coerce_tool_output_for_ptc` reading the mark, as it stands. Upstream's own bridge has the same gap for a tool that takes an injected `tool_call_id`, because it runs that tool with a tool call too, and it should set the mark there. Integration tools are not covered: their results are text blocks, not a dict.
