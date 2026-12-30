# 0061 - Failures that last in the search

**Accepted.** In `perturb.dev/v3alpha1` the search places, from each call
where it can, every failure that lasts and every outage that the definition
names. Sites record their `ordinal`, exposures count treatment rows, and a
failure that lasts contains the single fail at its call, both in the search
and when two searches are compared
([#76](https://github.com/yoichiozaki/perturb/issues/76)). `perturb.dev/v1`
searches are unchanged.

## Context

- The search failed each call once. An agent that retries for ever passed a
  depth-3 search with 14 of 14 candidates, and no candidate took a service down
  for good.
- On [`experiments/domains/reconcile.json`](../../experiments/domains/reconcile.json)
  the broken and the fixed agent got the same search: 23 of 29 eligible sets
  and the same four findings. The definition's own outage, which tells them
  apart, was never placed ([ADR 0030](0030-outages-and-virtual-time.md)).

## Decision

- **Only what the definition names.** A `fail` or `timeout` rule with no
  `invocation` and a `limit` above 1 is placed as a failure that lasts, from
  each call of its operation (and agent, if it names one), with the rule's
  limit. Each `outage` rule is placed from each call into its domain, with the
  rule's `limit`, `ms` and `until`. These effects come after all the others at
  each site, in the definition's order, so earlier candidates keep their
  numbers.
- **Why opt-in.** The issue proposed a lasting failure at every call and an
  outage of every domain that is never released. In a trial run that failed
  every `require` and `min` check of every agent, the fixed ones too: a
  failure that never ends stops any goal, whatever the agent does. Such a
  finding says nothing about the agent. A rule in the definition says how long
  the failure lasts, so the finding is a claim about that failure.
- **Candidate faults.** A failure that lasts is written
  `{"operation", "kind", "agent", "start", "limit"}`, and an outage
  `{"kind": "outage", "domain", "start", "limit"}`, with `ms` and `until` when
  the rule has them. `start` is the call's number in the arm, which is the
  number that rule windows count. Commands print them as
  `fail on tell from call 2 by agent, at most 2 calls` and
  `outage of payments from call 3 for 30000 ms`.
- **Ordinal.** Each site in `boundary.calls` records `ordinal`: its number
  among the arm's calls when every arm made it at the same number, else 0. A
  failure that lasts or an outage fits only a site with a positive ordinal;
  elsewhere it counts as `incompatible`. Readers derive the ordinal from the
  arms' `call` events and refuse a document that states another.
- **Exposures count rows.** A rule that lasts can inject at many calls of one
  treatment. Each treatment row counts once per rule: `applied` if any of its
  injections applied, else `unknown` if any stayed unknown, else
  `ineffective`. For a rule that names one invocation this is the count it was
  before.
- **Containment.** A failure that lasts from a call contains the exact fault
  of its kind at that call. The search skips it as a superset when that fault
  is a finding. `compare-search` uses the same rule: the earlier search's
  `boundary.calls` shows which call had the lasting failure's `ordinal` after
  the same earlier faults. A later finding of a failure that lasts is then
  `masked` by the earlier finding of that single fail, not `new`.

## Consequences

- On `reconcile.json` at depth 2 the broken agent's search runs 35 of 41
  eligible sets and has 7 findings. Finding 5 is
  `response_loss on issue_refund #1 by agent then outage of payments from call 3 for 30000 ms`
  (`check-2`). The fixed agent's search runs that set and passes it. It still
  exits 1 because of other findings, such as a failed `notify` (`check-3`). At
  depth 1 the fixed agent's only outage starts at call 1. Without the outage
  rule the two agents' searches are the same again: 23 of 29 sets and four
  findings each. `conformance/compare.py` checks all three facts across the
  three command lines.
- The issue expected "from call 2". After the lost reply, call 2 is `notify`,
  which is outside payments, so the first call into the domain is the status
  read at call 3. The definition's own rule starts at call 2, and for this
  agent both outages fail the same calls.
- Shared vectors in [`conformance/boundary.json`](../../conformance/boundary.json)
  cover outages from each call, an unnamed agent, containment, exposures per
  treatment row, an outage on an operation tried alone and nine forgeries.
- `explore.html` lists each failure that lasts and each outage among the
  effects the search placed. "Not searched" is gone, and so is the planned
  `omitted.unplaced`.
- The harness (reference application A) places only single `fail` and
  `replace` faults. Its candidate counts do not change.
- A `v3alpha1` `explore.json` written before this change has no `ordinal` and
  is refused. `v3alpha1` is not frozen until 2.0.0-rc.1.
- Call budgets (`experiments/budget/search-down.json` in the exit test) are
  [#77](https://github.com/yoichiozaki/perturb/issues/77).
