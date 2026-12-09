Declare that this Slack turn needs no message sent to the person who asked; after it succeeds, end the turn and do not call it again.
Use this only when the current Source Context routes the response to Slack; its schema stays visible on every surface for prompt caching, which is not permission to call it.
On the web, answer through a normal assistant message, or end without text when silence is warranted; do not call this tool.
Only for a turn that genuinely warrants silence (see Slack Replies in Source Context); anything the asker needs now goes through `slack_reply`.
`reason` is one short sentence, read only by the operators of this agent.
`confirmation` must be typed out exactly as: "The user cannot see anything I do not send to Slack."
