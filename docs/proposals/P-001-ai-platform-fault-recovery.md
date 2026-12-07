# P-001: AI Platform fault recovery policy for the async path (spec change proposal)

- **Status:** Draft. Not approved. The owner has not reviewed it. No approved spec is edited by this document.
- **Raised:** 2026-12-05, during [T-029](../tasks/T-029-ai-platform-async-path.md), after the independent reviews.
- **Affects:** [AI Platform spec](../specs/ai-platform/spec.md) revision 13, sections 8.1 (retry policy) and 8.2 (reaper). Requirements touched: INV-14, INV-16, INV-28, AC-41, AC-42, AC-43.
- **Rule:** [copilot-instructions.md](../../.github/copilot-instructions.md) rules 4 and 15 (a conflict between implementation and spec is a change proposal, never a silent edit).

## 1. Problem in plain words

Spec 8.1 says an infrastructure failure (a database or Redis error, a crash) makes the job raise, and the queue retries it up to 5 times. The code does not do that today. When `execute_request` meets an unexpected error after claiming a request, it ends the request `failed` with `execution_abandoned` and then re-raises. The queue retries, but the retry finds a finished request and does nothing. So the queue's retry is dead for every infrastructure error, and a request that could safely have been retried is lost.

Retrying everything is not safe either. A retry after a provider call may pay for a second call.

## 2. The three situations

| Case | Situation | Money at risk | Recommended policy |
| --- | --- | --- | --- |
| A | Fault after the claim, before any reservation or provider call | None. Nothing was reserved or sent. | Release the lease (fenced by owner and epoch), return the request to `queued`, re-raise so the queue retry applies. This is what spec 8.1 already says. Implemented in T-029 follow-up F3 once the design is approved. No spec change needed. |
| B | Provider call finished with a confirmed failure (provider error, invalid output after repair) | The failed call is already settled | Terminal `failed`, handler returns normally. Already what spec 8.1 says. No change. |
| C | Fault after a reservation was made and the provider outcome is unknown (the call may or may not have been sent or charged) | A repeated call may be charged twice | Do not retry automatically. Keep today's behavior: the request ends `failed` with `execution_abandoned`, the reserved record stays for the reaper, which abandons it and charges the estimate (INV-14, never undercount). |

## 3. Conflict with approved text (needs the owner)

1. **Spec 8.1, retry policy, second bullet.** It says all infrastructure failures raise and are retried by the queue. Case C must not be retried, so the bullet is too broad. Proposed replacement text (not applied):
   > Infrastructure failures before the first reservation of an attempt raise after the worker releases its lease, and `JobQueue` applies its existing policy. An infrastructure failure after a reservation exists for the attempt (provider outcome unknown) ends the request `failed` with `execution_abandoned`, publishes `ai.request_failed`, leaves the reserved record to the reaper and raises, so the job is dead-lettered by the queue without a second claim.
   Open question for the owner: should the handler raise (the queue records it, and the job is dead-lettered after its attempts) or return normally in case C? Raising keeps the failure visible on `jobs:dead`; the retries then find a terminal request and do nothing.
2. **Spec 8.2, expired leases.** The reaper re-enqueues a request whose lease expired more than 180 s ago while `attempt_count < 5`. If the worker died after sending a provider call, the next worker pays for the call again. The reaper abandons the old `reserved` record after 360 s (charging its estimate), so the first call is accounted for, but the second call is a new charge. This is the hard-crash risk. T-029 implements the spec as written and does not change it.

## 4. Options for the hard-crash risk (not decided)

- **(a) Accept the risk as specified.** A crash during a call can double-spend, bounded by 5 attempts and the budget limit. Cheapest, matches the spec.
- **(b) Fail instead of re-enqueue when a usage record is `reserved` or `abandoned` for the latest attempt.** The reaper then ends such a request `failed` `execution_abandoned` rather than retrying it. Needs a spec 8.2 change and a test; no schema change expected.
- **(c) Provider-side idempotency.** Not available for the current providers; out of scope.

Recommendation: (b), because a double charge is a worse failure than a failed request the caller can resubmit. This is a recommendation only.

## 5. What T-029 does meanwhile

- Case A: implemented in F3 after the owner approves the design note.
- Cases B and C: behavior unchanged.
- The reaper: behavior unchanged (spec 8.2 as written).
- No spec text is changed until the owner approves this proposal.

## 6. Owner input so far (2026-12-07)

The owner accepted task decision D-I in [T-029](../tasks/T-029-ai-platform-async-path.md): in case C the handler records the terminal `failed` / `execution_abandoned` state and publishes `ai.request_failed` in one transaction, leaves the reserved record to the reaper, returns normally and never retries; it raises only when that terminal state or event cannot be persisted. This answers the open question in section 3, point 1 (return normally). It is a decision for the T-029 implementation, not an approval of this proposal: the spec text in sections 3 and 4 (the 8.1 wording and the 8.2 hard-crash risk) is still unapproved and this document stays `Draft`.

## 7. Approval

| Step | State |
| --- | --- |
| Owner review | Not requested yet |
| Decision (SDD-D-11, Proposed) | Not approved |
