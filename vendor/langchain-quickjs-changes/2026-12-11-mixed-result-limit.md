# Hold an eval's text next to its images to the result limit

**Verdict: upstream as-is.** A result limit that an image can bypass is wrong for every caller.

**Changed:** `langchain_quickjs/_format.py` (adds `truncate_text_blocks`), `langchain_quickjs/middleware.py` (`_make_tool_output`).

## What

When an eval's final value is an array of images and strings, `render_result` sends each string as its own text block and summarizes the value as placeholders such as `[text] [image/png]`. `format_outcome` truncated only that summary, so the strings reached the model whole. `_make_tool_output` now fits those text blocks into one `max_result_chars` budget, marker included: text is kept up to the limit, and everything past it becomes a single trailing `… [truncated N chars]` block. Image blocks are kept.

## Why

Without it, adding one image to a result lets any amount of text into the model's context, past the limit that keeps a single tool result from crowding out the conversation.

## Upstream

The same truncation in `_make_tool_output` (or `render_result` taking the limit). Arrived with [deepagents#8112](https://github.com/langchain-ai/deepagents/pull/8112) in langchain-quickjs 0.4.1.
