Schedule the bound recovery thread to investigate again in 1–60 minutes.
Replaces its previous scheduled follow-up.
For an existing Robin-owned pause, use reasonable backoff (for example 5, 15, 30, then 60 minutes) while an outage is unchanged.
When allow_test_exceptions is enabled, do not use follow-ups to postpone a completed failed workflow's dequeue-or-accept decision or wait for an outage to recover.
When exceptions are disabled, follow-up investigations and outage recovery remain available.
These investigations do not spend validation attempts and continue for Robin's own pause even after the original batch expires.
No shell polling loop or separate automation is needed.
Ordinary waiting is not an escalation condition.
