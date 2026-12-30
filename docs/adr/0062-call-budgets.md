# 0062 - Call budgets

**Accepted.** In `perturb.dev/v3alpha1` a `calls` check bounds how often an arm
calls one operation. When the call cap stops an arm that already breaks such a
check, the arm is `Failed` with the issue `exhausted` instead of `Aborted`, and
the run goes on ([#77](https://github.com/yoichiozaki/perturb/issues/77)).
`perturb.dev/v1` is unchanged.

## Context

- "My agent must stop after three tries and hand off" had no check. With the
  search service down (`fail`, `limit: 256`) an agent that retries for ever
  reached the call cap (R-SCHED-10). The arm ended `Aborted ["aborted"]`, the
  run ended `incomplete` (exit 3) and no check was evaluated. The loop is the
  defect, but it looked like a stopped run.
- A metric cannot state the bound: an aborted arm has no metrics. With
  [`search-down-v1.json`](../../experiments/budget/search-down-v1.json), which
  states it as `max retries 3`, the broken agent exits 3, never 1, and
  `explore --depth 3` passes it in 14 of 14 candidates: one failure per call
  never makes it try more than four times.

## Decision

- **The check.** `{"kind": "calls", "operation": O, "max": N}`, with an
  optional `agent`, N from 0 to 256. O must be registered when the definition
  is bound. The check passes when the arm records at most N `call` events of
  O (by that agent, when it names one). Every recorded call counts, also one
  that a fault or an outage ended; the call the cap refused is never
  recorded. It needs no metric, so it is never `missing-N`, and it judges
  controls and treatments alike. Its canonical fields are `kind`,
  `operation`, `max` and `agent`, in that order.
- **`v3alpha1` only.** A `v1` reader does not know `exhausted`, so a `v1`
  definition with a `calls` check is refused.
- **Exhausted.** When the call cap stops an arm, no host defect has latched and
  at least one `calls` check is already broken, the row is `Failed`. Its
  issues are the `check-N` of every broken `calls` check, in order, followed by
  `exhausted`. It has no metrics, facts or decisions, because the scenario
  never returned. Other checks are not evaluated. A `Failed` row does not end
  the run, so the next trial runs. Otherwise the row stays `Aborted
  ["aborted"]`, as do a cooperative stop and a stop after a latched defect.
- **Readers.** An `exhausted` row must be `Failed` without metrics. Its other
  issues must be exactly the `calls` checks its events break, and at least one.
  It must show the cap: `max_calls` call events, or more than 2,028 events. Like
  an aborted arm, it may end owing an injection. Readers cannot tell the cap
  from a host that stopped at that point, which is why the record must show
  the cap.
- **Counting.** A treatment whose issues end with `exhausted` counts as failed
  when every rule applied. This holds in the search, where its candidate is a
  violation, and in the statistics, as for an unhandled fault
  ([ADR 0060](0060-crashes-count-in-v3-statistics.md)). With `changed`
  checks the call cap's stop blocks attribution, as an unhandled signal does,
  because the changes were never confirmed.
- **Harness.** `harness.limit("search", at_most=3)` (Python) and
  `harness.Limit("search", atMost: 3)` (C#) add the check after the rules'
  checks and before the answer check. TypeScript has no harness yet. Its rule
  text is "search is called at most 3 times". A broken limit reports the calls
  made, and `reproduce` refuses a saved definition that judges the limit
  differently.
- **The metric of the negative control.** `retries` counts the searches after
  the first, as the issue states, so `max retries 3` allows four searches. That
  is why one failure per call passes the search at depth 3.

## Consequences

- The built-in target `search` (one read, `search`) and
  [`search-down.json`](../../experiments/budget/search-down.json) are the exit
  test. The broken agent's treatment makes 64 calls and is
  `Failed ["check-1", "exhausted"]` (exit 1). The fixed agent tries three
  times, escalates and hands off (exit 0).
- With the lasting failure of [ADR 0061](0061-failures-that-last-in-the-search.md),
  the search finds the loop. At depth 1 the broken agent has one finding,
  `fail on search from call 1 by agent: check-1 exhausted`, in 3 of 3 sets. At
  depth 2 it has three findings in 9 sets. The fixed agent passes 9 of 9 at
  depth 2 and 21 of 21 at depth 3. `conformance/compare.py` checks both
  definitions across the three command lines.
- Shared vectors in [`conformance/budgets.json`](../../conformance/budgets.json)
  cover canonical forms, 12 refused definitions, an unregistered operation, 7
  runs and 14 forged records.
- `explore.html` and `report.html` describe the check and the issue, and the
  report counts an exhausted treatment in the failure rate as stats.json does.
- A run record or search written before this change has neither the check nor
  the issue, so it still reads. `v3alpha1` is not frozen until 2.0.0-rc.1, where
  the check kind `calls` and the issue `exhausted` freeze.
