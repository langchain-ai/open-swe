Send a reply to the current Slack conversation, also visible in the Web UI; plain assistant messages are not delivered to Slack.
Use this only when the current Source Context routes the response to Slack or explicitly authorizes a Slack reply, or when an event-subscription turn explicitly directs rollout/deployment results to the Slack thread where that check was requested (report those results in the dashboard too).
Its schema stays visible on every surface for prompt caching; that is not permission to call it.
Otherwise, when the response channel is web, answer through normal assistant messages; do not call this tool or search for another Slack tool, even if Slack appears in the history.
Follow the latest surface handoff, subject to the rollout/deployment exception above.
`response_type`: `"progress"` for a reply you will keep working after; `"final"` for anything that leaves the asker holding the ball (the answer, the outcome, a failure, a blocking question, an approval request).
`message` is standard Markdown, concise and leading with the result; mention users as <@USER_ID>.
When a decision belongs to a specific person (such as account consent, author-only readiness, or a sensitive approval), set `option_user_id` to that person’s Slack user ID.
Never make a recipient-scoped decision clickable by everyone.
Follow the Slack Replies rules sent with any turn that replies in Slack for length, code blocks, links, `options`, `option_responses`, and `option_user_id`.
