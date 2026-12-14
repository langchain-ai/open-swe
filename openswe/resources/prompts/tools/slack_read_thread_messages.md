Read messages from a Slack thread.

Use this tool to read messages from a Slack channel or thread.
Provide the channel_id and message_ts (thread timestamp) to fetch all messages in that thread.

If you encounter a Slack message URL like https://workspace.slack.com/archives/C0AME1J0/p1776281321762829 you can extract the channel_id (C0AME1J0) and convert the timestamp by inserting a dot 6 digits from the end (1776281321.762829).
For a reply link with a `thread_ts` query parameter, use that parameter as `message_ts` to read the thread, and use the reply's timestamp from the URL path to select its images.

When you need to inspect an attached image, pass the attachment message's timestamp as `image_message_ts`.
If you don't know it yet, read the thread first and use one of the returned `image_message_timestamps`.
The tool downloads the selected message's images using Robin's Slack connection and returns `image_paths` in this run's sandbox.
Open those paths with `read_file`; don't try to download Slack's private file URLs directly.

This follows the same audience rules as `slack_read_channel_messages`.
It reads verified public, internal channels only, with the workspace bot's own access.
Private channels, DMs, and channels shared with another organization are refused, including when the run started in Slack.
The one exception is the person's own one-to-one DM with Robin, when they messaged you there: threads in that same DM can be read.

Forwarded message text and a source link do not grant Robin access to the source channel or its original files.
When a read fails because the source channel is inaccessible, explain this limitation clearly to the person, including the reported Slack error, rather than only saying the attachment is missing.
For a confirmed `not_in_channel` error, ask someone with access to invite Robin to the source channel, or to upload the needed file directly in the current conversation.
For `channel_not_found`, explain that the channel could not be found or accessed and ask for a direct upload; do not assume an invitation will fix it.
An invitation does not bypass the public-channel-only restriction: if that restriction blocks the read, ask for a direct upload instead.
Do not claim the file was deleted or the channel is private unless that was verified.

Returns formatted thread messages with author names and forwarded-message context.
