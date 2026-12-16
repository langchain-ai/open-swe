# Merge queue runtime

The runtime supports native GitHub queue observation and the earlier custom candidate/smoke-validation mode.
Native observation never builds commits, dispatches tests, posts checks, or merges PRs.
Native validation and shared-result publication are separate integration steps.
A custom smoke pass is not permission to merge either.

## Native observation

Configure the repository binding's `merge_queue_config` with:

```json
{
  "mode": "native",
  "repository": "example/queue-canary",
  "repository_id": 123,
  "operator_emails": ["operator@example.com"]
}
```

The existing App needs only Contents, Metadata, and Pull requests read for this observer.
No dispatch URL, signing secret, workflow digest, or check-write access is used.
The repository must already have an integration binding.
Configure the App's `merge_group` subscription in addition to PR/review/push events.
Signed webhooks schedule coalesced durable wakeups; the recurring minute job recovers missed deliveries.
Event payloads never supply candidate state: every wakeup reads the current GitHub queue through the configured App.

The observer atomically replaces `merge_queue.native_snapshot`, including an observation timestamp, target SHA, queue entries, PR heads/review decisions, and candidate parents.
Membership is reconstructed from a continuous chain of merge commits rooted at the observed target, with each second parent matching its PR head.
`baseCommit` can be a preceding candidate, not main.
Inconsistent prefixes remain observations but produce no usable successor candidate until reconciled.
Candidates are keyed by SHA; an empty queue removes them from the current view.
Transport, permission, and incomplete-response errors preserve the last snapshot and its timestamp for the next reconciliation; a snapshot is never test evidence.
Observation currently supports merge-commit queues and at most 100 entries; larger queues are rejected rather than silently truncated.
Queue configuration is not read: GitHub restricts that field separately from entries.
Before enabling validation, verify merge method, limits, and deadlines through an authorized operator or backend relay.

Before switching modes, stop **all** previous custom controllers, including any external owner, and drain their work.
The persisted transition requires a paused queue without a live lease, active requests/attempts/batches, or uncleaned custom refs.
Switching back to custom mode is rejected.
Updated custom workers also reject native queues; this does not fence an older binary that predates the mode field, so stopping those replicas is required.
Observation continues while paused.
Use GitHub or the authenticated control gateway for native queue operations; the old dashboard membership controls reject native mode.

Before enabling native validation, independently verify enqueue/dequeue and trusted check-reporting authority under the intended App or relay.
Read access and webhook receipt do not prove write permissions.
The eventual gate issuer must be isolated from general agent credentials and candidate workflow code.

## Configuration

The following settings describe **custom mode** (`mode` defaults to `custom`).

Configuration lives in PostgreSQL, in the nullable `integration_repository.merge_queue_config` JSONB column.
Bindings default to NULL, which disables both the API and controller.
An operator can configure one canary repository binding with this object; its routing ID comes from the row:

```json
{
  "repository": "example/queue-canary",
  "repository_id": 123,
  "dispatch_url": "https://dispatcher.example/api/v1/merge-queue/dispatch",
  "workflow_digest": "<sha256 of the reviewed merge_queue_validate.yml bytes>",
  "operator_emails": ["operator@example.com"],
  "policy": {
    "checks": {
      "required-check-name": {
        "app_id": 101,
        "workflow_path": ".github/workflows/check.yml"
      }
    },
    "max_batch_size": 1,
    "collection_seconds": 900,
    "validation": {"dispatch_actor_id": 202}
  },
  "retention_days": 90
}
```

These are illustrative identifiers.
Use the repository's numeric GitHub ID, the actual required-check sources, and the gateway's GitHub App bot **user ID** for `dispatch_actor_id`.
The repository must already have an integration binding.
Startup refuses multiple configured canary repositories.
Apply the additive migration before deploying this runtime; set the column back to SQL NULL to disable it.
Configuration is read at startup, so restart all backend replicas after changes.
Only operators with database access can edit it; the routing API and agent tools do not expose this field.
Jobs and HTTP callers cannot supply policy, GitHub credentials, or target repositories.

Repository unbinding is refused while its binding has queue configuration or any queue row references it, including paused queues and retained history.
Disable queue processing while retaining the repository binding; clearing configuration alone does not permit unbinding a retained queue.
Queue ownership changes require an explicit operator handoff, not unbind/rebind: a new binding never automatically adopts retained queues, evidence, or leases.

The existing Robin App supplies repository-scoped tokens with Contents write and Actions, Checks, Metadata, Pull requests and Statuses read.
It needs no Actions write or queue-specific branch-rule bypass.
Install the reviewed workflow on the canary's `main`; the controller verifies its digest before GitHub reconciliation.
Expired database deadlines still reconcile during a GitHub outage.

Workflow dispatch uses a separately deployed gateway.
Set the operator-managed HTTPS `dispatch_url` and store `MERGE_QUEUE_DISPATCH_SECRET` (at least 32 random characters) only in the backend and gateway secret stores.
Never pass this secret to agent sandboxes or general-purpose agent tools.
Local agent shells are disabled wherever it is present.
The gateway owns its GitHub credentials and must reject ordinary agent credentials.

The gateway contract is a POST containing `contract` (the version-1 validation request) and `expires_at` (the persisted attempt deadline).
The `X-Merge-Queue-Signature` header is the lowercase hex HMAC-SHA256 of the exact UTF-8 body with the shared secret.
Redirects are never followed.
The gateway must verify the signature, expiry, configured repository and numeric ID, exact candidate ref/SHA, current main/workflow revision, reviewed workflow digest and reserved `MERGE_QUEUE_DISPATCH_ACTOR_ID` variable.
The workflow actor is the gateway's bot, not the Robin App.
Dispatch only `merge_queue_validate.yml` on `main` with the unchanged `contract` input.

Before sending to GitHub, the gateway commits a durable receipt keyed by attempt ID and bound to the request body.
Duplicate requests never dispatch again, even following restart or an uncertain GitHub response.
It returns 204 for accepted or already-recorded requests and 4xx for rejected inputs.
A failure before entering the receipt transaction returns 503 with `X-Merge-Queue-Retry-Signature`: the lowercase hex HMAC-SHA256 of `b"retry:" + body` with the shared secret.
Only that authenticated response permits retrying the exact request, up to three deliveries with one second between them, within the worker's existing timeout.
Three such failures reject the attempt immediately.
Receipt/dispatch failures, unsigned 5xx responses and transport errors remain uncertain and go to run discovery.
An accepted request is not successful validation: Robin independently verifies GitHub runs, jobs and artifacts.
Failed delivery can consume an attempt without starting a run; discovery and the saved deadline handle that case.
A 409 rejection is receipt-less, so when Robin's fresh read shows main moved or GitHub rebuilt the candidate, Robin discards the attempt and validates the new candidate without spending budget.
GitHub dispatches on `main`, not a commit, so main can still move after the gateway's check; once a fresh read confirms main moved, Robin cancels a run that started on a newer main and refunds its attempt, since it tested nothing; the attempt stays as a superseded record so its checks are cleaned up like any other.

## Human controls

The signed `/merge-queue/control` endpoint delegates human authorization to the configured gateway; a matching Robin user identity is required, but `operator_emails` and personal GitHub write access do not restrict this path.
The existing Robin pause route still requires both, and automatic recovery still requires its configured operator.

### Automatic diagnosis and recovery

Native validation can opt into a continuing Robin investigation by adding `recovery` to the repository binding's existing `merge_queue_config`:

```json
{
  "recovery": {
    "channel_id": "<recovery-slack-channel-id>",
    "operator_id": "<linked Robin users.id UUID>"
  }
}
```

Invite Robin to the configured recovery-notification channel before enabling this setting.
The channel must allow internal operations, have Robin as a member, and be readable with the existing Slack integration.
Choose a linked GitHub/Slack user whose verified email is in `operator_emails` and who can access the queue repository.
Apply the additive pause-ownership migration before deploying.
Omitting `recovery` preserves existing configuration hashes and disables automatic diagnosis.

A failed validation binds one durable MDA/Slack thread to its sequence.
The dashboard investigation is private to its configured operator; outcome notices are posted to the configured Slack channel.
The minute reconciler recovers missed job deliveries; keyed jobs deliver changes and scheduled investigations to the same owner.
The `merge-queue-recovery` skill uses read tools for diagnosis and guarded tools for exact-PR deferral, policy-enabled workflow exceptions, retries, and rare escalation.
Conflict repair defaults to on for the `langchain-ai/langchainplus` queue when recovery is configured, and off for other queues.
An explicit `recovery.repair_conflicts` value overrides the default.
Set it to `true` to authorize automated pushes and normal requeueing under the configured operator, or `false` to disable repair.
The operator must have those GitHub permissions; the queue controller's read-only credential cannot be used for either write.
Robin starts a private, repository-scoped repair thread only for an exact, confirmed conflict or unmergeable removal by the configured dispatch bot.
It correlates the exact enqueue event observed before the dequeue with the latest removal instead of matching timestamps.
It skips changed heads, manual removals and other removal reasons (including failed validation deferrals).
The repair agent only pushes an unambiguous conflict resolution.
It waits for checks and required review on the verified head before normal queue entry, without bypassing any branch protections.
Ambiguous repairs and blocked requeues are left for the operator.
Robin replies to the original Slack notice with the verified PR status, at the end of the two-hour repair window.

For a confirmed pre-existing flake in a quarantine-aware LangChainPlus job, the recovery agent can quarantine the exact tracked test in Homebase before requesting a retry.
The quarantine is shared with CI, not limited to the batch.
Quarantine alone does not waive required checks: the new run fetches a fresh quarantine snapshot and requires passing validation or a separately recorded workflow exception before landing.
The bound recovery tool uses Robin's bot credential for production Homebase, not the operator's Engineering kit.
It checks the current failed candidate and both retry budgets before writing.
Set the workflow quarantine endpoint to production Homebase and verify in a controlled queue run that a retry picks up only the intended new identity.

GitHub schedules non-blocking LangChainPlus advisory CI hourly at minute 7 (UTC), independently of queue recovery.
The run compares its `main` SHA with the previous scheduled run’s SHA regardless of outcome, skipping the suites if `main` has not moved.
With recovery and validation configured, Robin polls for failed scheduled runs and investigates PRs and direct commits in the recorded range.
The GitHub App needs Actions read access, not `workflow_run` subscriptions.
Each verified failure gets one internal alert and a private investigation.
Robin opens a focused fix PR as the GitHub App only after verifying the defect still affects current `main` and checking for an existing fix.
An hourly run's recorded range helps triage, but does not authorize quarantine or culprit attribution.

For an approved retry whose candidate, base and queue members are unchanged, the controller reopens the failed attempt once and asks the gateway to rerun the failed suite in the same GitHub run.
The gateway accepts it only for its own failed service-validation dispatch when every failed job belongs to one suite, and reruns that suite's trusted setup job.
GitHub repeats the setup job and everything that depends on it, so the suite fetches a fresh quarantine snapshot and passing suites and smoke are not repeated.
The attempt keeps its contract, deadline and check; the rerun spends a recovery decision but no attempt.
Both services then require attempt 2's result artifact and passing jobs from that run.
A refused rerun, failures in smoke or several suites, or a second retry falls back to a fresh dispatch.
Deploy the gateway before the controller; until then reruns are refused and retries stay fresh.

The dispatch gateway owns GitHub writes: workflow dispatch and reruns, passing-check publication, and native queue removal.
Robin's controller retains diagnosis, pause/resume state, and outcome reconciliation; its native-queue GitHub token is read-only.

The gateway policy `allow_main_advance` (default false; enable with a new policy revision) permits successful tests to approve a replacement candidate after main advances, only for the same ordered queue entries and PR heads under unchanged validation policy.
The check records both tested and accepted SHAs; failed old runs retry on current main within the original batch budget, while changed membership requires fresh testing.
The same compatible advance carries a recovery workflow exception or a culprit deferral to the replacement candidate, so automated commits to main do not force a retry; deploy the gateway before Robin starts sending deferral `acceptance`.

Deferral sends a `POST` to the sibling `deferrals` endpoint of the configured `dispatch_url`.
The request includes the exact original dispatch body, recovery request key, queue entry ID, PR number/head SHA, and persisted batch deadline.
Its signature is HMAC-SHA256 over `b"deferral:" + body` with the existing dispatch secret.
The gateway verifies the original dispatch receipt and current workflow policy, repository, candidate lineage, and selected member before recording a single durable deferral intent for that attempt; it can include multiple exact members via `additional_members`.
Deferral only removes explicitly selected candidate members; queued PRs that share their commits remain subject to normal validation.
The recovery deadline remains bounded to one day after the original attempt deadline, allowing a timed-out attempt to be diagnosed within the batch's remaining budget.
The gateway uses its configured App with repository-scoped `merge_queues: write`, plus read-only contents, metadata, and pull requests.
Neither the gateway nor Robin repeats an uncertain removal: Robin reads GitHub to confirm the outcome and requires a fresh validation attempt for the surviving candidate.

Deploy the gateway's deferral endpoint and durable receipt support before deploying Robin's caller.
Verify actual removal in a canary queue after both sides are deployed before broader rollout.

Only confirmed removals generate author-tagged notices.
Missing author mappings route to the configured operator.
Notices include attribution, evidence, a suggested fix, and requeue instructions; pending notices and receipts live with the sequence.
Slack metadata and a stable client message ID reconcile uncertain sends.
Delivery failures retry through the existing job queue and remain eligible for reconciliation; inspect worker errors if Slack access needs restoring.
Routine waiting produces no notifications.

Robin can resume only its exact current outage pause.
Repeating `paused=true` preserves the current pause ownership.
An explicit `manual_hold=true` revokes Robin's ownership and requires a human to resume.
Pausing a running queue through the operator endpoint always creates a manual hold.
Follow-ups use their own scheduling cadence (1–60 minutes) and survive batch expiry; they do not spend validation attempts.
Resume preserves original deadlines and budgets and never requeues ejected PRs.
Escalation alone does not pause other work; an ambiguous dequeue still pauses for operator review.
Adding recovery configuration alone does not enable workflow exceptions; they require the separate signed gateway policy described below.
Direct passing-check overrides, force merges, and automatic fix PRs are not granted by recovery authorization.

Removing `recovery` stops automated work.
Changing its channel/operator invalidates old thread authority; an operator must handle any existing recovery sequence before changing that binding.
Existing pause/resume controls remain available.

### Operator endpoints

All endpoints use dashboard session cookies and the dashboard mutation-origin check.
Bearer/API-key credentials do not authenticate these endpoints.
Access is limited to the configured repository binding and current GitHub repository access.

Under `/dashboard/api/merge-queue/{routing_id}`:

- `GET` lists active requests in `items`, pause state and the active batch ID.
  Use `page_size` (default 20, maximum 100) and the returned `next_cursor` as `cursor` to continue; `next_cursor: null` ends the list.
  Ordering is priority descending, then creation time and ID.
  Pages reflect the live queue: restart without a cursor when refreshing after priority changes, which can move entries across the boundary.
  `GET /batches/{batch_id}` shows candidate and attempt status.
  Both reads use a consistent database snapshot without taking the queue's write locks.
- `POST /requests` accepts `number`, `head_sha`, an idempotency UUID `request_key`, and optional PR-number `dependencies`.
  It requires repository write access and records intent before reviews finish.
  The worker separately checks admission.
- `DELETE /requests/{request_id}` withdraws the caller's intent.
  Operators may withdraw another person's intent.
  Withdrawal invalidates an affected batch.
- `PATCH /pause` accepts `paused` and optional `manual_hold` (default `false`).
  Repeating `{"paused": true}` preserves automatic recovery; `{"paused": true, "manual_hold": true}` takes manual control of an existing pause.
  A new operator pause is always manual, and `{"paused": false}` resumes it.
  `manual_hold=true` requires `paused=true`.
- `PATCH /requests/{request_id}/priority` accepts `priority` and only affects unbatched requests.
  Both mutations require an operator email from the current stored user identity and repository write access.

Registration starts paused.
An operator resumes explicitly.
Pause stops new batch/dispatch work; already dispatched validation and cleanup can still reconcile.
Startup registers a keyed minute job, retaining existing requests, pause state, and running job claims.
GitHub failures are retried by subsequent reconciliation; there is no one-time GitHub availability requirement during startup.

## Ownership handoff

### Integration-routing cutover

Treat migration from environment-owned routing to flat integration bindings as a coordinated cutover, not a rolling queue-runner upgrade.
Old and new routing edits are not dual-written.

1. Quiesce admin routing writes through the dashboard, API, and agent tools before applying the routing migration.
1. Pause queue admission, then stop and drain old schedulers and workers on every replica.
   Reconcile in-flight dispatches and external check/result publication before migrating or starting the new runtime; pausing alone does not stop that work.
1. Apply the migration and verify repository bindings, workflow-start grants, Slack modes, and the queue's new routing binding before resuming writes or queue processing.

Binding-qualified job keys, configuration-generation checks, and native provenance checks fence work handled by the new runtime only.
They do not fence an older binary or an external publisher already in flight.
Never run old and new queue runners concurrently.

### Queue-owner changes

Enable only after inventorying and stopping the previous queue owner and reconciling its in-flight work.
Import remaining human intent with provenance and fresh admission; never import passing evidence or leases.
Stop old admission, scheduler and worker paths on every replica.
Retain repository access needed by the restricted gateway, while ensuring no legacy controller can resume.
Configuration removal alone is not an immediate fence for running replicas.
Never run two queue owners concurrently.
Keep deployment identifiers, credentials, rulesets and live evidence in private infrastructure tooling.
Native mode delegates eventual merging to GitHub and must not enable a custom promotion executor.
Neither mode grants the agent-accessible App queue bypass.

With `allow_test_exceptions` enabled in a new signed policy revision, normal recovery has three outcomes:

1. A passing workflow allows the batch to merge automatically.
1. A failed workflow with proven culprit PRs causes Robin to dequeue those PRs and validate the survivors.
1. A failed workflow without a proven culprit after bounded investigation causes Robin to accept the batch through a recorded workflow exception.

The third case includes test defects, flakes, pre-existing failures, infrastructure/setup failures, and unresolved causes; keeping the queue moving takes priority over complete passing validation.
Robin must disclose uncertainty and missing coverage rather than claim the failure is harmless.
This can allow a real regression to land if investigation does not identify its culprit.
The existing protocol names `except_tests`, `allow_test_exceptions`, and `tests` remain compatible; `tests` identifies failed tests, jobs, or steps.
Robin records the acceptance rationale, observed evidence, owner attribution, and a fix or investigation next step; the gateway trusts that decision and publishes a passing queue gate for that candidate only.
The original workflow remains red, and confirmed exceptions are announced in the recovery Slack thread.
With exceptions enabled, Robin must not pause the queue for workflow failures; operator pauses and controller authority, identity, budget, and deadline guards still apply, so this is not a guarantee against GitHub or controller outages.
The capability is disabled by default; until enabled, existing evidence-based retries and outage pause/follow-up/resume behavior remain available, and validation must pass before landing.
Deploy Homebase support and Robin's recovery instructions before enabling `allow_test_exceptions` in a new Homebase dispatch policy revision; older Homebase images reject exceptions with service validation.
