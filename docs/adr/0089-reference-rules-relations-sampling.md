# 0089 - Reference rules for relations, call budgets and sampling

**Accepted.** The reference interpreter decides `agrees`, `changed`,
`committed`, `calls` and goals from ten numbered rules, `R-REL-1` to
`R-REL-10`, and computes a run's assurance from nine, `R-SAMPLE-1` to
`R-SAMPLE-9`. The Python, C# and TypeScript engines must write the same rows,
verdict and assurance
([#94](https://github.com/yoichiozaki/perturb/issues/94), slice 3;
[ADR 0018](0018-metric-relations.md),
[ADR 0027](0027-sampling-and-tolerance.md),
[ADR 0053](0053-checks-that-judge-only-controls.md),
[ADR 0060](0060-crashes-count-in-v3-statistics.md),
[ADR 0062](0062-call-budgets.md)).

## Context

These checks and the assurance decide verdicts, and only hand-written vectors
checked them. `conformance/compare.py` compares three engines with each other,
so it sees a shared mistake only where an experiment has a fixed answer. A copy
of the Python engine that logs each decision where a plausible mistake would
differ showed how little that is. Over every function of `compare.py` but
`verify_record_bounds`, it never decided any of these:

- a `changed` that stayed equal in a treatment, or a relation without an
  operand;
- a goal whose metric the treatment does not supply;
- a claim that nothing committed, beside an unknown effect;
- a capped arm that had latched a defect;
- a confidence that the required treatments meet exactly;
- a treatment that stopped before every rule applied.

## Decision

- **The split.** `R-REL` holds the checks that relate what one arm observed to
  something other than a fixed limit: another metric (`agrees`, `changed`), the
  kind of arm (a goal), the arm's commits (`committed`) or its calls (`calls`).
  The outcome `exhausted` belongs to it, because only a broken `calls` check
  gives it. `R-SAMPLE` holds what a declaration adds to a record: an assurance,
  and nothing to any arm. The chance draw stays `R-SCHED-5`, and `R-SAMPLE-1`
  says that a declaration leaves it alone.
- **A mutant per rule.** The mutants are mistakes that read like the rule: an
  equal `changed` that fails a treatment, an absent operand read as zero, an
  exhausted arm that names only its first broken budget, a confidence met
  exactly that asks for one treatment more.
- **Workload language.** Two steps, each needed by a clause that no script could
  reach. `attempt` stores the running operation's call in a counter, so that a
  metric can claim a call for `committed`. `omit` leaves a metric out of what an
  arm returns. A control without the metric would not pass, so only a step can
  take one from a treatment alone.
- **Vectors.** `expected` has an `assurance`, the record's seven values in order,
  when the definition declares independent sampling.
- **Sampled definitions.** Random relations rarely hold in a control, which ends
  the trial: 28 of the first 104 sampled definitions reached a treatment. The
  generator now asks the interpreter for the control and mostly draws checks
  that it passes, budgets near the calls it makes, and faults without filters or
  that pick a branch. `--sweep` also relates and samples a quarter of the
  definitions of the other workloads, which puts caps and budgets inside
  gathers and beside late, redelivered and failed calls.
- **Common-mode mistakes.** `COMMON_MODE` gains a wrong rule in all three engines
  for `R-REL-2`, `R-REL-4`, `R-REL-6` and `R-REL-10`, one for each kind of
  check, and for `R-SAMPLE-3` and `R-SAMPLE-5`, one for the bound and one for the
  count. They are decisions of the list above, so `compare.py` cannot see them.
- **Controls per engine.** `conformance/mutations.py` had none for several of
  these rules. It gains 41, so that each of the 19 rules has one in each engine.
- **The contract's wording.** It called `agrees`, `changed` and `evaluator`
  checks "v1 only", while the three engines and the schema also accept them in
  `v3alpha1` and refuse them in `v1alpha1` alone. It did not say that a
  declaration changes no draw and adds no trial, nor that a reader accepts an
  `Aborted` arm that shows a broken budget at the cap, because a host may stop an
  arm at any call. It now says all three.

## Consequences

- Four scripts give `conformance/oracle.json` 98 cases, 68 curated and 30
  sampled, and 88 forged records. The earlier cases are unchanged, which is why
  the new scripts are generated last. Six of the cases use the effects of
  [ADR 0091](0091-reference-rules-effects.md): a call that an outage ended
  spends a budget, and a late or redelivered request claims its own call.
- The three SDKs wrote the interpreter's record for every case on the first run,
  and for 3,000 more sampled cases after ADR 0091 was merged. No engine and no reader changed.
- Each of the 19 rules broken in one engine at a time fails that engine's oracle
  test.
- A rule has one mutant but several clauses. Of 49 more wrong clauses in the
  Python engine, the first vectors missed four. Three were gaps, which new
  cases close: another operation's unknown effect, a failure without a
  tolerance, and `required` computed in floating point, which asks for three
  treatments instead of two at a tolerance of 7000 and a confidence of 9100. The
  fourth changes nothing, because a stopped arm never hands its facts over.
- The interpreter still imports no SDK (`conformance/fitness.py`), so the kill
  criterion of #94 does not apply.

## Limits

- `evaluator` checks run host code and `attested` ones an SDK's profile
  evaluator. Neither is a rule that the interpreter could compute.
- The statistics, pools and comparisons made from records stay outside, and with
  them the reasons `repeated_seed` and `uniform` that only a pool has.
  [`assurance.json`](../../conformance/assurance.json) and
  [`sampling.json`](../../conformance/sampling.json) hold their vectors.
- No script records 2,028 events, so the event cap, which also exhausts an arm,
  is untested here.
- The interpreter checks what a claim in a metric is held against, not that the
  host measured it well.
