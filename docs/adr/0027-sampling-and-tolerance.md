# 0027 - Sampling and tolerance in definitions

**Accepted.** A `perturb.dev/v3alpha1` definition may declare how its trials
sample (`sampling`) and the failure rate a pass must rule out (`tolerance`,
`confidence`). A run of independent trials then records an `assurance` that
both readers recompute, and the run's verdict is the assurance's
([#36](https://github.com/yoichiozaki/perturb/issues/36), slice B;
[ADR 0020](0020-road-to-2.md)).

## Context

A 1.x pass says that no declared check failed in the trials that ran. Twenty
clean treatments of an agent that fails one trial in twenty happen 36% of the
time, so the archived `gpt-5.4-nano` run of the broken `model-outage` host
passed 20 of 20 and exited 0. `pool --bound` (1.12, slice A) states which
failure rate a pool rules out, but the bound is chosen by whoever pools, after
the runs, and the definition, the run, its JUnit file and its exit code still
say passed.

The Wilson interval was reported only when treatments varied, a heuristic for
"these are samples". A scripted simulator that varies its traces is not a
sample of anything, and a live model that repeats one trace still is. Neither
the record nor the reader could tell which the host meant.

## Decision

- **The definition declares.** A `v3alpha1` definition may end with, in this
  order:
  - `sampling`: `scripted` (every trial follows one scripted path) or
    `independent` (trials are independent samples of one system, such as a
    live model);
  - `tolerance`: 10 to 9999 basis points, only with `independent`. A failure
    is any failed check: the run bounds the probability that a treatment
    violates any declared check;
  - `confidence`: 5000 to 9999 basis points, only with a tolerance, 9500 when
    absent. The canonical definition always states it.

  `v1` and `v1alpha1` definitions refuse all three: their records state no
  assurance. A `v3alpha1` definition without `sampling` keeps the 1.x meaning.
- **One tolerance per run.** The issue proposed a tolerance per check. With
  no failure allowed, a run passes every per-check tolerance exactly when it
  passes the smallest, and a pass is a statement about the treatment, not about
  one check, so the definition states one. This is a deliberate deviation from
  #36.
- **The run records its assurance.** With independent sampling, `run.json`
  has `assurance` after `verdict`: `bound`, `confidence`, `evaluated`,
  `failed`, `required`, `verdict` and `reason`, the shape `pool.json` already
  used. `required` is the smallest n with (1 − tolerance)^n ≤ 1 − confidence,
  computed in exact integer arithmetic (59 for 5% at 95%). Without a tolerance,
  `bound`, `confidence` and `required` are null and the run is incomplete
  (`no_tolerance`): independent trials that state no tolerance claim nothing.
  The first rule that holds decides:
  1. `violation` (`failure`) when the arms are a violation or an evaluable
     treatment failed;
  2. `incomplete` (`attrition`) when the arms are incomplete or fewer
     treatments were evaluated than planned;
  3. `incomplete` (`no_tolerance`) when no tolerance is declared;
  4. `incomplete` (`repeated_seed`) when pooled runs repeat their draws;
  5. `incomplete` (`too_few`) when fewer than `required` were evaluated;
  6. `incomplete` (`uniform`) when every treatment of an undeclared pool
     repeats one pattern;
  7. otherwise `passed`.

  The run's `verdict` and exit code are the assurance's, and `passed`
  requires it, so 20 clean independent treatments against 5% exit 3. Both
  readers recompute the assurance from the rows and the design and refuse a
  record whose assurance differs, is missing, is present without independent
  sampling, or states `true` or `4.0` for a count.
- **The interval follows the declaration.** `wilson95` is reported for
  independent sampling whenever a treatment was evaluated, never for scripted
  sampling, and by the 1.x rule (more than one pattern) when undeclared.
- **A declared definition owns its gate.** `pool --bound` is refused for a
  definition that declares sampling. A pool of independent runs is judged by
  the declared tolerance over the summed counts, its verdict is that
  assurance's, and the runs' arms feed it, so three 20-trial runs that are each
  too few pass together. A pool of scripted runs has no assurance. Runs whose
  seeds agree modulo 10,000 repeat every chance draw, so a pool that holds two
  of them, or one record twice, is `repeated_seed`, with or without a
  declaration.
- **A comparison follows the declaration.** Declared sampling selects the
  method: scripted runs compare exactly, independent runs by Newcombe's
  interval. With a declaration, attrition on either side turns `improved` into
  `insufficient`, in the paired result too: the missing treatments could have
  failed. Undeclared definitions keep the 1.x rules.
- **A search does not sample.** Exploration enumerates fault schedules and
  judges each by its arms, so both entry points refuse a definition that
  declares independent trials, and both `explore.json` readers refuse a search
  record that claims them. A scripted declaration explores as before.
- **Every surface states it.** `run --dry-run` prints the declaration, the
  evaluable treatments the tolerance needs and, when one run cannot supply
  them, how many runs to pool or how many trials to plan. The CLI summary,
  `replay`, `assert_passed`, the HTML overview and JUnit state the assurance;
  JUnit adds a testcase `assurance`, an error when the run is too few or has no
  tolerance, skipped when the arms already show the failure or the attrition.
- **Hosts see the seed.** Python `Session.seed` and C# `Trial.Seed` expose the
  run's seed, so a seeded stand-in for a model can vary with it.

## Consequences

- The exit test is the built-in target `outage`: a refund commits, then the
  model call fails, and a seeded stand-in for the model misreads the failure as
  a failed refund about one trial in ten (SHA-256 of `outage:{seed}:{trial}`,
  983 of 10,000 trials over seeds and trials 1 to 100) and refunds again. The
  broken host sends a fresh key each time; the fixed host sends the order as an
  idempotency key. Seed 1 is the smallest seed whose first 20 treatments are
  clean. [`experiments/outage/outage.json`](../../experiments/outage/outage.json),
  59 trials at 5%, exits 1 for the broken host (4 failures, at trials 28, 40, 55
  and 56) and 0 for the fixed one (Wilson upper bound 6.1%).
  [`outage-20.json`](../../experiments/outage/outage-20.json) exits 3
  (`too_few`) for both, and
  [`outage-v1.json`](../../experiments/outage/outage-v1.json), the same 20
  trials under v1, passes the broken host: the negative control. Pooled, seeds
  1, 2 and 3 of the 20-trial definition pass the fixed host and fail the broken
  one (3 failures); seeds 1 and 10001 are `repeated_seed`.
- [`conformance/sampling.json`](../../conformance/sampling.json) holds the
  shared vectors: valid and invalid definitions, the stand-in's draws, the
  runs, 14 edits of recorded runs, pools and comparisons.
  [`conformance/assurance.json`](../../conformance/assurance.json) grows to 34
  cases with null tolerances, declared pattern counts, repeated seeds and every
  step of the precedence. C# `Assurance.Evaluate` now takes the rule's inputs
  as Python `_assurance` does.
- At the release candidate, `sampling` becomes required in `perturb.dev/v3`,
  so that no frozen definition leaves its sampling unstated.

## Limits

- Independence is the host's declaration. A reader checks that the assurance
  follows from the rows and the design; it cannot check that the trials were
  independent. A deterministic simulator declared `independent` passes after 59
  clean trials although it sampled one path. The record keeps the declaration,
  so a reviewer can see it.
- Chance draws are a deterministic sequence, not random samples: a draw is
  `(seed + trial*1009 + rule*9176 + call*7919) % 10000`. `independent` should
  describe randomness in the system under test. Seeds that differ by a multiple
  of 1009 modulo 10,000 reuse the same draws some trials apart; only exact
  repeats are refused.
- A pool states its seeds and its verdicts, but it cannot show runs that were
  left out. Decide the runs before looking at them.
- The tolerance covers the treatments under the definition's faults. It says
  nothing about the fault-free system or about faults the definition does not
  inject.
