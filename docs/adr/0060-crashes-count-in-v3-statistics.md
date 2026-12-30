# 0060 - A crash on the fault is a failure in v3 statistics

**Accepted.** In `perturb.dev/v3alpha1` a treatment that ended on an unhandled
fault (issues exactly `["unhandled"]`) is evaluated, and failed, when every
rule of the design applied in it. `stats.json`, `comparison.json` with its
`paired` section, `pool.json`, the run's `assurance` and the HTML report all
count it. `perturb.dev/v1` keeps its formulas
([#79](https://github.com/yoichiozaki/perturb/issues/79)).

## Context

- A treatment was evaluable only when it was Passed or Failed, injected, and
  had only `check-N` issues. An arm that let the injected signal escape is
  Failed with the issue `unhandled` (R-OUT-6), so the statistics left it out
  as if the fault had never reached it.
- On 20 trials without declared sampling, a variant whose 20 treatments all
  violate a check compared with one whose treatments crash on the fault in 18
  trials and pass in 2. `compare` said `improved`, paired too, with
  `evaluated: 2, failed: 0` and only the warning `attrition`. The search counts
  the same crash as a failed candidate, so two parts of the tool disagreed about
  one treatment.
- With independent sampling and a tolerance the arm's verdict was already
  `violation`, but the assurance stated fewer evaluated treatments than ran and
  no failure among them.

## Decision

- **The rule.** A `v3alpha1` treatment whose issues are exactly `unhandled` is
  evaluable when every rule of the design has an `inject` event that applied
  (its exposure is `applied`, or absent). It counts as failed. This is the
  search's test for crediting an unhandled treatment with a failure, so the
  search and the statistics now agree.
- **Not every crash.** A crash before a rule fired, or after a rule that
  changed nothing, stays excluded, as a check failure with a `miss-N` or
  `unexposed-N` issue is: neither shows what the agent does under every fault
  of the design.
- **One predicate.** Each runtime decides evaluability in one function that
  knows the record's version and design (`_evaluable(row, run)` in Python,
  `Statistics.Evaluable(run, row)` in C#, `evaluable(run, row)` in TypeScript),
  and the HTML report's `eligible(run, row)` follows it.
- **v1 unchanged.** A `v1` or `v1alpha1` record keeps its numbers, so
  comparisons and pools of published records do not move.

## Consequences

- The example above, as `v3alpha1`, evaluates 20 treatments on each side, 20
  and 18 of them failed. `compare` says `no_detectable_change` with the
  Newcombe method, paired too, and warns of no attrition. Its `v1` twin still
  says `improved` with `attrition`. The shared vectors are the `crashes` section
  of [`conformance/sampling.json`](../../conformance/sampling.json).
- A `v3alpha1` record whose treatments crash reports a higher `failure_rate`
  and fewer `excluded` treatments than the same run as `v1`. `attrition` no
  longer warns for those treatments, and the assurance counts them as failures.
- A reader recomputes the assurance with the same rule, so a `v3alpha1` record
  written before this change that holds such a treatment and declares
  independent sampling is refused: its recorded `evaluated` and `failed`
  differ. `v3alpha1` is not frozen until 2.0.0-rc.1.
