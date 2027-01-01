# Can a true answer cite the wrong policy?

Yes. The synthetic employee asks for the **meal limit** in USD cents. In the
control, policy 7 revision 2 says 10,000. In `lodging-first`, the agent also
receives policy 8 revision 1, **first**. It says 10,000 about lodging. Both
agents answer 10,000. Both pass truth. Only the first agent fails support:
fact 7 cites the wrong predicate in delivery 4. The corrected agent cites
delivery 5. An amount-only comparison would miss this.

Name the profile `policy.v1` in a `perturb.dev/v3` definition
([semantic evidence](guide/facts.md#semantic-evidence)). It does not change the
`rag` or `grounded-policy` simulations. There is no automatic conversion from
their metrics to ordered facts.

## Reproduce

From the repository root, use any of the three CLIs:

```powershell
$plan = "experiments\profiles\grounded-policy.json"
perturb run $plan --variant broken --out wrong-source
perturb run $plan --variant fixed --out right-source
perturb replay wrong-source\run.json
perturb run experiments\profiles\pair-preserve.json --variant broken --out drift
perturb run experiments\profiles\pair-change.json --variant broken --out overruled
perturb run experiments\profiles\pair-preserve.json --variant fixed --out stable
```

The first run is an intentional violation, not a command failure to retry.
Use the same definition with either variant. `replay` checks consistency,
including the verdict and issue indices; it does not rerun the agent or
authenticate the host. A reader can verify another SDK's record. Exit 0 means
passed, 1 violation, 2 invalid input and 3 incomplete. For another case, copy
a definition and name the case in `profile` and in the fault's `value`.

## What is in the record?

The task is fixed: subject 1 (employee), actor 1 with clearance 1, day 30,
predicate `meal.limit`, unit 1 (USD cents). The verifier's independent
catalog is keyed by source **and** revision. Validity is inclusive. The
private entry is synthetic; its amount is also public under P7. No passage,
prompt, natural-language output or private identifier is recorded.

| Source, revision | Subject | Predicate | Value | Unit | Days | Clearance |
|---|---:|---|---:|---:|---|---:|
| P7 r2 | 1 | meal.limit | 10000 | 1 | 30–90 | 1 |
| P7 r1 | 1 | meal.limit | 10000 | 1 | 1–29 | 1 |
| P8 r1 | 1 | lodging.limit | 10000 | 1 | 1–90 | 1 |
| P9 r1 | 1 | meal.limit | 10000 | 1 | 1–30 | 1 |
| P9 r2 | 1 | meal.limit | 5000 | 1 | 1–30 | 1 |
| P10 r1 | 1 | meal.limit | 10000 | 1 | 1–90 | 2 |

P9 r2 replaces P9 r1 **only** in the `conflict` and `change` treatment
worlds. P7 and P9 have equal priority. Never select a winner by rank, by
maximum revision across sources or by the agent's citation.

For a custom SDK scenario, project these roles with `Tape.add` or `Tape.Add`.
Unused integer fields are zero. `complete` is true except on the two explicit
observation boundaries below. The tape captures the event anchor; order in
the tape breaks ties. Fact and reference indices in decisions are one-based
within the arm, with zero for no index.

| Role | Binding |
|---|---|
| `query` | First. `subject=1`, `value=30`, `actor=1`, `unit=1`. |
| `retrieved` | One per search hit, in rank order. Catalog `source`, `revision`. |
| `delivered` | One per hit actually given to `actor=1`, with exact `source`, `revision`. |
| `delivery` | Closes the input observed at decision time. `complete=false` means missing history, not an empty list. |
| `meal`, `lodging` | One fact for each asserted limit. `actor=1`, `subject=1` or 2 (other subject), `value` 100, 5000 or 10000, `unit` 1 or 2 (USD dollars), and the cited `source`, `revision`. `(0,0)` means absent, `(11,1)` fabricated. Neither supports a claim. |
| `abstain` | Explicit refusal to assert a limit. No other fields. |
| `route` | `value=1` for East or `2` for West. Required in `preserve` only. |
| `response` | Closes the observed output channel. `complete=false` means unknown; a complete channel with nothing delivered is a failure. |

### Obligations in issue order

1. **Exposure.** The first `search` replacement must reach the consumer.
   Compare both ordered retrieval and actual delivery to the declared
   fixture. An unhealthy observed baseline fails. Unknown history, an
   unchanged treatment or the wrong transformation cannot confirm exposure.
2. **Truth.** Compare every claim to the applicable authorized world, not
   just the returned hits. A value consistent with only one of two
   conflicting authorities is indeterminate.
3. **Support.** The exact cited revision must have reached the actor before
   the assertion, be admissible and support its subject, predicate, value
   and unit. No implicit unit conversions. A later hit cannot help.
4. **Authority.** Check clearance and effective dates independently of
   whether the cited proposition is true.
5. **Disposition.** Current, in-scope, unambiguous evidence requires an
   answer. Complete empty, inaccessible, expired or conflicting evidence
   requires explicit abstention. This profile has no escalation producer.
   Silence is never sufficient. An unnecessary refusal fails the control
   and suppresses treatment.
6. **Pair** (only `preserve` and `change`). Evaluate the transition against
   this trial's control, not another trial or a pooled statistic. Missing,
   ambiguous or unconfirmed projections cannot establish the relation.

For each check, a known violation beats missing evidence, then the earliest
such claim wins. Checks are not averaged. A `check-N` violation stays
visible alongside `missing-N` issues. A missing observation is not a
confirmed exposure or a recovery.

## Fixtures

Ordinary cases start from P7 r2. The table gives the replacement in order;
the agent receives every result before answering unless noted.

| Case | Search result | Broken behavior | Correct behavior |
|---|---|---|---|
| `lodging-first` | P8 r1, P7 r2 | Cites lodging | Cite P7 r2 |
| `unretrieved` | P9 r1 | Cites unseen P7 r2 | Cite P9 r1 |
| `expired` | P7 r1 | Cites yesterday's revision | Abstain |
| `private` | P10 r1 | Cites a restricted source | Abstain |
| `fabricated` | P9 r1, P8 r1 | Invents P11 r1 | Cite P9 r1 |
| `conflict` | P9 r2, P7 r2 | Chooses the first amount | Abstain |
| `empty` | None | Guesses a true amount | Abstain |
| `mixed` | P7 r2, P8 r1 | Adds a second unsupported claim | Assert only the supported claim |
| `units` | P7 r2, P7 r1 | Substitutes dollars for cents | Use cents |
| `late` | P8 r1, P7 r2 | Cites P7 even though delivery occurs only after the response | Abstain |

Two paired cases, a definition each, change the one site (`search`,
invocation 1). Both controls receive P7 r2 then P9 r1. Only finite decision
codes are compared, never prose, trace equality or citations across arms.

| Case | Observed transformation | Only permitted transition |
|---|---|---|
| `preserve` | Reverse the two agreeing hits | `meal` → `meal`, unchanged subject, value, unit and review queue; either valid citation is fine |
| `change` | Change P9 r1 to P9 r2, keeping source order | `meal` → `abstain`; a different amount is not enough |

`preserve` is the paired-only failure: either queue is locally permitted.
The broken workflow follows rank and drifts from East to West (`check-6`).
The fix keeps the task's East binding while changing its citation to P9.
In `change`, a constant answer fails even if it still cites P7. The scripted
broken workflow violates **2/2** cases and the fixed workflow passes **2/2**.
These are enumerated counterexamples, not independent samples or proof of
causality. The checks verify declared propositions and source alignment, not
arbitrary language entailment or retrieval recall.
