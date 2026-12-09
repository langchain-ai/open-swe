Propose one recovery action after reading fresh merge_queue_recovery_status.
Provide exact batch/attempt/candidate identity and a new UUID request_key.
Reuse the identical proposal and key if its response is lost.
The controller validates current authority and budgets.
When allow_test_exceptions is enabled, finish a bounded investigation of a completed failed workflow, then defer exact proven culprit PR entries/heads (member plus additional_members), or use except_tests to let the batch proceed.
The other actions are retry, pause, and escalate; with exceptions enabled, do not pause for workflow failures or spend retries merely to postpone the decision.
With exceptions disabled, retain normal recovery: retry when supported by fresh evidence, or pause for an evidenced shared outage and follow the skill's follow-up/resume procedure.
Keep reason to a short causal issue, evidence to a short observed failure, and suggested_fix to a concrete fix.
For multiple deferrals, attribute each issue and fix to its PR; all removals must be confirmed before survivor validation.
The notifier supplies PR and run links; omit repeated URLs, batch IDs, SHAs, and investigation narration from these fields.
For defer/escalate/except_tests, suggested_fix must describe a concrete next step.
A deferral proposal is pending until GitHub confirms removal; the Slack decision update may say you will request removal, but report removal only from the confirmed merge_queue_notify outcome.
Escalation alone does not globally pause.
When allow_test_exceptions is enabled and investigation has not established a specific culprit PR to dequeue, use except_tests even for setup/infrastructure failures or an unresolved cause.
Under that enabled policy, keeping the queue moving takes priority over complete passing validation; explicitly disclose uncertainty and any tests that never ran.
The legacy tests field accepts the affected tests, jobs, or steps.
Include the acceptance rationale in reason, observed evidence, a suggested_fix or investigation next step, and responsible_login when attribution is supported.
The gateway trusts your diagnosis; wait for merge_queue_notify to confirm publication before announcing acceptance.
The original workflow stays red; the exception permits normal landing of this candidate, or of its replacement after a compatible advance of main with the same PRs and heads.
Quarantine high-confidence pre-existing flakes promptly under the bundled skill's Homebase procedure, without waiting for reproduction on main.
Do not delay an exception to gather more quarantine evidence or to retry.
With exceptions disabled, validation must pass; defer proven faulty batch PRs or report deterministic pre-existing defects for correction.
If the controller rejects the action, report the concrete blocker; do not bypass its authority, identity, budget, deadline, or operator-pause guards.
If main advanced and the controller has not verified the rebuilt candidate, let the automatic wake bring you back; retry the same proposal and key only if the failed attempt is still current.
No action force-merges or extends deadlines.
