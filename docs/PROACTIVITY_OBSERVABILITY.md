# Proactive heartbeat telemetry

## Datadog: did the scheduler fire?

Filter to the production deployment and search for:

| Question | Logs Explorer query |
|---|---|
| Did a scheduled tick start or finish, even with no opted-in users? | `service:openswe ("Proactive heartbeat tick started" OR "Proactive heartbeat tick finished")` |
| What happened on each person's beat? | `service:openswe "Proactive heartbeat finished"` (group by `@outcome`; filter on `@manual` to separate manual runs) |
| Did a person's beat fail? | `service:openswe "Proactive heartbeat failed"` |
| Did Robin offer help, and where? | `service:openswe "Proactive offer recorded"` (filter by `@check_in_id` to join to the beat; `@offer_thread_id` is the thread the offer went to) |

The scheduler runs hourly at `0 * * * *` UTC, including weekends.
Set up the missing-tick monitor to check for a tick-start log after each expected tick (for example, with 30 minutes of grace).
Compare tick-start and tick-finish counts to spot a tick that began but did not finish.
Track per-person failures separately: a finished tick does not mean every beat in it succeeded.
This change supplies the log signals; it does not provision the monitor.
