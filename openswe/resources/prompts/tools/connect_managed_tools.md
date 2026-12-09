Offer cards to connect the person's own accounts to LangSmith Managed Tools services (Linear, Notion, etc.).

Managed tools (`mcp_lmt_*` or an added server's name) run on the private thread owner's accounts.
Unconnected kit tools fail and say to call this; an added server lists tools only once connected.
Then, or when asked to connect, call this with the relevant service names in `services` rather than claiming no access; leave it empty only when asked to connect everything.
Only for a thread you run for its private owner.

Returns the services offered.
Slack posts the card as your final reply: don't reply again.
Success means offered, not connected.
If `continues_automatically`, a new run follows once connected: stop, don't retry.
Otherwise an API key is needed (its button) and the person asks you to continue.
If LangSmith sign-in is needed, the card offers it; tell them to sign in and ask again.
Nothing waiting means already connected (tools load next message) or not a LangSmith service; Slack was already told.
