Schedule a one-shot re-trigger of the current thread after a delay or at a specific future time.

Use this when you need to poll or check back on something later — e.g. waiting for a deploy to complete or an external process to settle.
To wait on a GitHub pull request's CI, start a `/baby-sit` watch instead: GitHub's check events wake you when CI finishes or fails, without polling.
Robin rounds the due time up to the next whole minute.
This is when the wakeup is eligible to run, not a guaranteed start time.

Pass exactly one of:
- delay_minutes: Whole minutes from now, from 1 to 43,200 (30 days).
- wake_at: A future ISO 8601 timestamp with an explicit UTC offset or Z, at most 30 days away (e.g. 2027-01-04T09:00:00-06:00).
  If the time zone is unclear and affects the requested time, ask rather than guessing.

Optional:
- prompt: Optional message to send to the thread when it wakes up.
  If omitted, a default polling prompt is used.

Returns a dict with ``success``, ``cron_id``, ``scheduled_for`` (ISO UTC), and ``thread_id``.
