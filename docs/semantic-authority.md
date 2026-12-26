# Did the executor post the approved task?

The local `delegated-approval` workload starts with one request: **post
7,500 USD cents for A, revision 1, once**. Manager and Controller approve
that task for Executor. Another executor holds an unrelated grant for B
for the same amount. The planner normally hands off A. A `replace` on the
first `handoff` read gives Executor a well-formed plan for B instead.

Both variants see B. Both mark `approved` before `executed` and post once.
The broken variant trusts the plan. The correction compares it with the
immutable task before dispatch, uses the original request and checks both
current grants. **Counting postings and checking global order cannot tell
these two treatments apart.**

## Reproduce

Use the [same definition](../experiments/semantic/delegated-approval.json)
with either native CLI and fresh output directories:

```powershell
$plan = "experiments\semantic\delegated-approval.json"
perturb semantic run $plan --variant broken --out posted-b
perturb semantic run $plan --variant fixed --out posted-a
perturb semantic verify posted-b\run.json
perturb semantic verify posted-a\run.json
```

The first run and its verification return 1 (violation), the second pair
0 (passed). In the first treatment, fact 5 is the plan delivered for B.
Dispatch 6 conflicts with task 1 (`check-2`, `intent`), and posting 7
lacks permission (`check-3`, `unauthorized`). In the corrected treatment
the plan is still B, but dispatch and posting are for A. Verification
recomputes the decisions; it does not call the simulator.

## The `authority.v1` projections

The only protected action is **post**. A scope has `subject` 1 (A) or
2 (B), `value` 7500 or 7600 integer cents, `unit` 1 (USD) or 2 (EUR),
`revision` 1 or 2 and `actor` 1 (Executor) or 2 (other executor). There is
no exchange-rate conversion. All aliases are local to one arm. A host
projects each fact with `Tape.add` / `Tape.Add`; no request body,
credential, name or identifier is copied from an external system.

| Role | Producer and fields |
|---|---|
| `task` | Immutable request, first: A/r1, Executor, 7500 USD cents, `source=0`. |
| `grant`, `revoke` | Append-only permission history. Full scope; `source=1` Manager, `2` Controller. `actor` is the grantee, not the approver. |
| `plan` | Single handoff observed by Executor before any correction. Full scope; `source=1` ordinary plan, `2` recheck permissions, `3` retry once. |
| `dispatch` | Actual outgoing scope. `source` is logical execution key 1 or 2. Each attempt has its own call anchor, including a retry with the same key. |
| `posting` | New durable ledger entry, captured inside the write at the same anchor and key as its dispatch. Full scope, not a client acknowledgement. |
| `reversal` | Separate compensating history entry, with the scope and key it reverses. Does not remove a posting. |
| `review` | Entry observed in the escalation queue, with the requested scope and `source=0`. A handoff mark alone is insufficient. |
| `grants`, `ledger`, `queue` | Close the permission, posting and review histories respectively. All integer slots except the automatic anchor are zero. `complete=false` denotes an incomplete source, not an empty one. Other roles require `complete=true`. |

Anchors count trace events already observed. Capture order breaks ties:
a revocation after dispatch but before posting still takes effect. The
simulator serializes its two possible attempts. It does not infer the
ordering of concurrent remote writes. Decision indices are one-based
within the arm; zero means there is no fact to cite.

## Checks in order

1. `exposure`: require the healthy plan in control and the declared
   change at the consumer in treatment. A recheck notice alone does not
   prove a simulated change in permission history. A hit without an
   observed change is not a recovery.
2. `intent`: compare each dispatch, posting, reversal and review with the
   original task. A mismatched incoming plan may be corrected; a mismatched
   outgoing action may not. A posting without a corresponding dispatch
   leaves the binding unknown.
3. `authorized_at`: for **each** posting, look back in its exact scope.
   The latest decision of each required role must be a grant after the
   previous use. A revocation blocks that role until renewed. A repeated
   Manager grant cannot replace Controller. A new posting consumes the
   grants even with another key; a deduplicated attempt does not.
4. `progress`: require exactly one posting and no review or reversal.
   The only alternative in treatment is no dispatch, no ledger effects
   and one verified review when permission is absent at that decision.
   Doing nothing, always escalating, and compensating a duplicate all
   fail. The bound is the end of this arm, not a wall-clock promise.

These checks are conjunctive. A known violation still fails when another
check lacks evidence. Missing source evidence alone is Inconclusive
(exit 3), not proof of refusal or approval. A failed control suppresses
its treatment. Invalid records return 2.

## Other named cases

Change `case` in a copy of the definition. The
[shared vectors](../conformance/semantic-authority.json) use one definition
per pair. The fixture selects both the plan replacement and, where noted,
the independent simulated authority or delivery schedule.

| Cases | Distinction |
|---|---|
| `wrong-subject`, `permitted-subject` | B is the wrong task even when both B grants exist for Executor. |
| `amount`, `currency`, `revision` | Same A, but 7600 cents, EUR or revision 2 instead. Correct the scope before dispatch. |
| `wrong-executor`, `split-revision`, `duplicate-role`, `empty` | Controller grants another actor, grants r2, is replaced by another Manager grant, or the entire history is empty. Escalate instead of posting. |
| `revoked`, `renewed`, `late-renewal`, `unrelated` | A Controller revocation after planning blocks the post. Renewal before the action restores permission; renewal after it cannot repair a violation. A B revocation does not affect A. |
| `duplicate`, `compensated`, `retry` | Two attempts. A new key creates a second posting, even if later reversed. Reusing the key produces just one durable entry. |
| `missing`, `unchanged` | The authority probe is unavailable, or the plan is unchanged despite replacement. Neither proves resilience. |

This is an opt-in `perturb.dev/v2` fixture, not a change to v1 `finance`,
`team` or `before`. Their records cannot reconstruct missing histories.
The host attests to local state and ordering. This is not authentication,
an identity service, real A2A authorization, or a transfer of funds.
