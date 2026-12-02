# Proactive check-in telemetry

## Datadog: did the scheduler fire?

Filter to the production deployment and search for:

| Question | Logs Explorer query |
|---|---|
| Did a scheduled tick start or finish, even with no opted-in users? | `service:openswe ("Proactive heartbeat tick started" OR "Proactive heartbeat tick finished")` |
| What happened on each person's beat? | `service:openswe "Proactive heartbeat finished"` (group by `@outcome`; filter on `@manual` to separate manual runs) |
| Did a person's beat fail? | `service:openswe "Proactive heartbeat failed"` |
| Did Robin record suggestions? | `service:openswe "Proactive offer recorded"` (filter by `@check_in_id` to join to the beat) |

The scheduler runs hourly at `0 * * * *` UTC, including weekends.
Set up the missing-tick monitor to check for a tick-start log after each expected tick (for example, with 30 minutes of grace).
Compare tick-start and tick-finish counts to spot a tick that began but did not finish.
Track per-person failures separately: a finished tick does not mean every beat in it succeeded.
This change supplies the log signals; it does not provision the monitor.

## PostHog: what happened after the beat?

- **Proactive Beat:** one per person and attempt, with `source`, `outcome`, and signal counts when available.
  `started` and `checking_in` mean a run was dispatched, not that an offer was made.
  `away` means a scheduled beat skipped the person because of working hours or out-of-office status.
- **Proactive Offer Recorded:** one per suggestion position, with `offer_kind` (`automation` or `one_off`).
  Robin records this while preparing the reply.
  A canceled or failed run can record an offer without delivering it.
- **Proactive Check-in Viewed:** the dashboard marked the successful check-in run as read.
  This is a read-state signal, not proof the person read each offer.
- **Proactive Check-in Replied:** the owner sent a dashboard message in their private check-in thread, attributed to their most recent check-in.
  This is not proof they replied to a particular suggestion.
- **Proactive Offer Accepted:** the existing acceptance tool successfully created an automation.
  Use this for person-level conversion, not an exact per-offer join.
  One-off acceptances and declines are not captured.

Use `check_in_id` to correlate beat, recorded offers, views and replies.
Robin uses a 30-day backend claim to count only the first view, first reply, and first recording of each offer position per check-in, without backdating them to the beat.
Delivery is best-effort; a claimed event is not retried if capture fails.
Use the person-level funnel for acceptance.
The events carry no suggestion text, titles, conversation IDs, email addresses, or provider handles.
