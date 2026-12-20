"""Robin as an Agent Client Protocol agent, served over a WebSocket at ``/acp``.

An ACP client, such as an editor, sees each of the person's Robin threads as a session:
a prompt is a message on the thread, and the thread's transcript, as the runtime keeps
it, is what the client is shown. Robin's tools run in its own sandbox, so the client's
files and terminal are never asked for.
"""
