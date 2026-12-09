Manage a Robin thread without deleting it.
Use rename with title to change a thread's title, including this thread, in cloud or desktop.
This preserves the chosen title against automatic retitling; no browser login or manual API request is needed.
Use resolve/unresolve to close or reopen it, and cancel to stop a run.
Use mark_read/mark_unread to change only the requesting person's read state, not anyone else's.
Use send_message to hand another thread work; when the run that handles it ends, its outcome comes back to this conversation on its own, so don't poll for it.
The exception is a send whose result has a note saying the busy thread may take the message into its current run; follow that note.
For a reply or a one-way update that does not ask for work, set expect_result to false so the receiving thread does not report back.
Leave it true for new work, even if that thread previously sent you work.
