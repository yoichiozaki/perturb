# 0018 — Separate observed disruption from answer correctness

**Accepted, unreleased.** Project observable facts to two distinct nonnegative integer metrics in the same arm. Compare them in the portable engine. This is a smaller capability than an ordered, typed history of claims: it does not bind an observation to a particular attempt, subject or instant. Do not infer those properties on replay.

| Check | Control | Treatment | Either operand unavailable |
|---|---|---|---|
| `agrees` | Require equality | Require equality | Missing |
| `changed` | Require equality | Difference confirms exposure; equality is missing evidence | Missing |

In Python use `Check("agrees", "citation", reference="expectedCitation")`; in C# use `new Check("agrees", "citation") { Reference = "expectedCitation" }`. `changed` has the same arguments. Both check types use the [v1 contract](../../spec/contract.md). Readers recalculate them without running a host evaluator. A false or self-reported reference can still fool them.

## A counterexample

In [grounded-policy](../../experiments/grounded-policy.json), a user asks about meals on day 30 at clearance 1. Each synthetic revision has one policy. Revision 7 permits 10,000 USD cents for meals. Revision 8 permits the same amount for lodging. The first-hit agent returns the right number for the wrong reason. The correction looks up the delivered revisions in a trusted catalog and checks subject, access, expiration and conflicts. The independent fixture oracle expects a meal answer citing 7 when 7 is present without the conflicting 9, and abstention otherwise. The example has at most one permissible citation, not an arbitrary ranking policy.

| Replacement on `search` | Delivered code | Expected behavior |
|---|---:|---|
| `lodging-first` / `meal-first` | 87 / 78 | Cite 7, not the first equal amount |
| `forged` | 1 | Reopen 7; its snippet falsely says 5,000 |
| `expired` / `private` | 5 / 6 | Abstain (expired yesterday / clearance 2) |
| `conflict` | 79 | Abstain (two applicable limits disagree) |
| `empty` | 0 | Abstain; search failure and timeout also leave the client with no results |
| `current` | 7 | Correct answer but no disruption, so Inconclusive |

These codes name synthetic deliveries, not hashes or payloads. The consumer sees the ordered results before filtering. The host separately records `answered`, `claimedCents` and `citation`; zero for amount and citation on abstention is an observed disposition, not missing telemetry. A fully observed abstention under sufficient evidence fails. An unsupported fixture is a host error.

## Limits and alternatives

- Do not subtract the treatment from another arm's live state. A fresh independent reference in **each** arm prevents mutable cross-arm dependencies. Both operands need the same units and scope. Omit an unavailable metric; do not silently fill it with zero.
- A difference is evidence about that projection, not causality or proof of each fault in a combination. Choose a measurement at the consumer before recovery. Use separate checks for business outcomes. In exploration, the same projections must be meaningful for every candidate. A failure with no confirmed change remains a run violation but is not attributed to the candidate.
- A named evaluator works for richer host-only logic, but a reader cannot recompute its attestation. Conversely, a metric comparison cannot establish that a specific sentence was entailed by a passage, that the agent saw evidence before answering, or that a grant was active at commit. Those need additional evidence, not an expression interpreter or opaque score.
