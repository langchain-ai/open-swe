Read the most recent top-level messages in a public Slack channel.

Use this to see what a channel has been talking about — the conversation around a request that names something you cannot otherwise see ("this error", "that PR", "the thing we discussed").
Provide the channel_id and optionally how many messages to read (default 30, newest last).

Available in private assistant threads and in Slack threads in verified public, internal channels.
Bot-triggered Slack runs can read only their current public channel.
Use recent alerts to locate earlier investigations before investigating a repeated failure.

Public channels only: this reads with the workspace bot's own access rather than the asker's, so a private channel, a DM, or a channel shared with another organization is refused.
One exception: when the person messaged you in their own one-to-one DM with Robin, you can read that same DM's earlier messages by passing its channel_id.
No other DM can be read.
Ask the person for what you need instead.

Channel history does not contain thread replies.
A message with replies is marked `[thread: N replies, thread_ts=...]`; pass that thread_ts to `slack_read_thread_messages` to read the thread itself.
