# 0009 — Fault exploration

**Accepted for 1.3.0.** `perturb explore` in both CLIs, Python `explore()` and C# `Runner.ExploreAsync` search the faults a definition allows for minimal fault sets that violate its checks. They write `explore.json` and one reproducing definition, `finding-N.json`, per finding. No record, definition field or existing output changes.

## Why

A definition tests the faults its author thought of. The faults that hurt in production are the ones nobody planned: a lost reply at the second write, a timeout on a status read that only happens after a retry. Random injection finds them slowly and cannot say when it has looked everywhere; Perturb's deterministic schedule (`seed`, `chance`) makes it reproducible but not systematic.

Two lines of work show how to be systematic. Filibuster (Meiklejohn et al., "Service-level fault injection testing", SoCC 2021, [doi:10.1145/3472883.3487005](https://doi.org/10.1145/3472883.3487005)) runs a passing functional test, records the remote calls, then re-runs it with a fault on each call and on combinations, and prunes the combinations that cannot add behavior. Lineage-driven fault injection (Alvaro, Rosen and Hellerstein, SIGMOD 2015, [doi:10.1145/2723372.2723711](https://doi.org/10.1145/2723372.2723711)) reasons backwards from a good outcome to the faults that could have prevented it. Exploration in Perturb follows Filibuster's forward search, because Perturb's trace already names every call and its commit, and because a forward search needs no model of the agent.

## How the search works

1. **Calls from the control.** The definition runs once. Its control arms, which inject nothing, must pass; their trace lists the calls. A call is identified as the k-th invocation of an operation by an agent, which is exactly what a fault with `operation`, `agent` and `invocation` selects, so a candidate is an ordinary definition and needs no new engine feature.
2. **Effects that can fire.** `fail`, `timeout` and `response_loss` go on every call they can affect. `response_loss` goes only on a write whose call committed; elsewhere it would never fire and the candidate would be Not Exercised. The definition's other faults keep their operation (and agent, if they name one): a `replace` value is a value of one read's type, and trying `changed`, a payee revision, on a status read produced a finding that said nothing about the agent. A definition's faults are therefore the vocabulary of the search.
3. **Breadth first, extended by what the fault revealed.** A candidate that passes is extended by the calls its own treatment made after its last fault, up to `depth` faults. Faults are ordered as they fire, so each reachable sequence is generated once, and a fault on a call the earlier fault prevented is never tried. The refund agent's status read and its second refund attempt exist only after the first refund fails; the search reaches them at depth 2.
4. **Minimal findings.** A candidate that contains every fault of a violating candidate is skipped. Breadth-first order runs every smaller set first, so each finding is minimal: every smaller set of its faults that can fire at all (a fault on the second refund attempt cannot fire without the fault that causes the retry) ran first and did not violate the checks.
5. **A budget.** At most `budget` candidates run (default 256), and a search the budget or a stop cuts short is `incomplete`, never `passed`, as a missed injection is never a pass.

A finding is a definition: the explored design with the finding's exact faults. It is the regression test the author would have written. On the safety-only refund definition, the search on the broken agent finds exactly one finding in 11 candidates: `response_loss` on the first `issue_refund`, the hand-written experiment. The fixed agent passes all 17 candidates, and the finding passes against it.

## Determinism across the languages

The order of sites, effects and candidates, the deduplication and the pruning are specified in the [contract](../../spec/contract.md), and both SDKs write `explore.json` and the finding files in one field order with two-space indentation. `conformance/compare.py` explores five definitions with both CLIs, both variants, and requires the files to be identical byte for byte, the refund search to match [`conformance/explore.golden.json`](../../conformance/explore.golden.json), and the finding to fail the broken agent and pass the fixed one in both languages.

## Limits

- **Determinism.** The search assumes that the agent makes the same calls under the same faults. A live model may not: a fault placed on a call that no longer happens misses, and the candidate is `incomplete`. Its verdict is one sample, so a finding needs repeated runs before it is a rate ([known limitations](../known-limitations.md)). [ADR 0010](0010-exploring-agents-that-vary.md) restricts the search to calls every trial made and counts each candidate's treatments.
- **Checks decide what a finding is.** Liveness checks ("a refund happens") fail under every fault that rightly ends in a handoff: exploring [`experiments/refund.json`](../../experiments/refund.json) as is reports 14 findings on the fixed agent. Explore with the safety rules that must hold under any fault.
- **Unhandled faults are findings.** An injected fault that the agent does not catch fails the arm, as in any run. The built-in fixed agents were fixed for one hypothesis each; exploration shows, for example, that the fixed policy-lookup agent does not handle a failing search.
- **Cost.** The number of candidates grows with calls × effects to the power of the depth; the budget bounds it. Each candidate runs the definition's trials.

## Rejected alternatives

- **Random search over seeds and chances.** It cannot say when the space is covered or give a minimal finding, and the schedule's systematic sampling is not independent randomness (contract).
- **Lineage-driven search.** It needs the causal support of the good outcome, which the trace does not record; marks are labels, not data lineage.
- **Placing every effect on every call.** It tried replace values on reads of another type and reported their failures as findings.
- **Shrinking after a random hit** (as property-based testing does). Breadth-first order gives minimal findings without a separate shrinking phase, which the two languages would have to implement identically.
- **A new definition field for exploration.** Candidates are ordinary definitions with exact faults, so every existing reader, report and gate applies to a finding unchanged.
