Set up the automation for a suggestion the requester just accepted, in their own private dashboard thread.

- `subject`: the short name of the task; it names the automation.
- `details`: the task exactly as they confirmed or rewrote it in their own reply.
- `triggers`: what fires it, as they agreed: a `schedule` (five-field cron and IANA time zone), or a GitHub, Slack or Linear event.

The automation only reads and reports, runs as them in private threads they own, and delivers by DM.
Tell them its name and when or on what it first runs.
