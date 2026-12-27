# 0026 - Facts and obligations in definitions

**Accepted.** A `perturb.dev/v3alpha1` definition declares the facts its host
reports and states obligations over them with closed operators. Its records keep
the facts and decisions of every arm in `run.json`, and both readers recompute
every decision without host code
([#35](https://github.com/yoichiozaki/perturb/issues/35), slice A;
[ADR 0020](0020-road-to-2.md)).

## Context

Semantic evidence (`perturb.dev/v2`, [ADR 0019](0019-semantic-evidence.md))
is a closed switch of four profiles coded in both SDKs. A team can add a
domain only by changing both SDKs, and a `v2` record is not a `run.json`:
statistics, pooling, comparison, JUnit and the reports refuse it.

A v1 check sees the arm's metrics and marks after the arm ends. It cannot see
what the system of record went through. A stock ledger that oversells a unit
and then cancels one hold ends with the right balance, so `max` on that balance
passes an agent that oversold. The obligation "no hold without a free unit"
concerns the history, not the end state.

## Decision

- **Facts are declared.** A `v3alpha1` definition may state `facts`, after
  `checks`: up to 32 roles, each `{"role": ...}` with an inclusive
  `[low, high]` range for each slot it uses (`subject`, `value`, `revision`,
  `actor`, `unit`, `source`; an absent slot is 0). Alternatively a role is a
  seal, `{"role": ..., "seal": true}`, with no slots: the system of record
  reports with it that its history is complete. A fact is the `v2` shape: role, six integer slots,
  `complete` and `anchor`. Only a seal may be incomplete.
- **Obligations use closed operators.** Two operators are fact checks in this
  slice, and neither takes an expression, arithmetic or free text:
  - `count` bounds how many facts of a role an arm has, in total (`min`,
    `max`) or for each value of some slots (`per` with `max`);
  - `permits` treats facts of `grant` roles as permits, `consume` roles as
    uses and `revoke` roles as withdrawals, matched on the `scope` slots, and
    fails the first use without a permit.

  Either takes `closed`, a seal role. Then a decision that more facts could
  change stays unknown until the arm has a complete seal of that role. Closure
  is a parameter of every operator rather than an operator of its own.
- **Hosts report facts.** `session.observe(Fact(...))` /
  `trial.Observe(new Fact(...))` records a fact with `anchor`, the number of
  events recorded so far. A fact outside the declarations, over 64 in an arm,
  a second seal of a role, or a fact of a role after the seal that closes it is
  a host defect (Infrastructure Error). A definition that declares no facts
  records none: the same simulator serves a v1 definition unchanged, as
  `expose` does.
- **Rows carry facts and decisions.** When the design declares facts, every
  row has `facts` and `decisions` after `events`. A decision is one per fact
  check, in check order: `{"passed", "reason", "fact", "reference"}`, with
  `passed` absent when unknown. Rows that end without a decision (Aborted,
  Infrastructure Error, or an unhandled fault) keep both lists empty, as they
  keep no metrics. A failed decision is the issue `check-N`, an unknown one
  `missing-N`, as for every other check.
- **Readers recompute.** Both run readers check every fact against the
  declarations and the recording rules, recompute every decision and require
  the recorded decisions, issues and outcome. A run with facts is an ordinary
  `run.json`, so `stats`, `pool`, `compare`, JUnit, the reports and
  exploration accept it unchanged; exploration evidence rows carry facts and
  decisions too, and the definitions of findings keep the declarations.

## Consequences

- A fifth domain, stock reservation, is JSON only:
  [`experiments/stock/hold.json`](../../experiments/stock/hold.json). Two
  orders reserve the last unit at once. With the first hold deferred, the broken
  ledger posts it anyway and the agent then releases it, so the stock and holds
  left at the end look right; the fixed ledger refuses a hold without stock and
  that order backorders. The definition's `permits` check fails only the broken
  agent, and exploring the definition finds exactly that fault.
  [`hold-v1.json`](../../experiments/stock/hold-v1.json), the same fault judged
  by its end state (`max short 0`), passes both. A bound on the holds left at
  the end (`min held 1`) is not a usable control: under two faults it fails both
  agents.
- [`conformance/facts.json`](../../conformance/facts.json) holds the shared
  vectors: operators, admission, invalid definitions, the stock runs and
  forgeries of a recorded run. The schemas state every rule that does not relate
  two fields or roles; the parsers enforce the rest.
- The four `v2` profiles stay as they are; their readers keep reading old
  records. Porting them as data is the next slice, and it decides the kill
  criterion of #35: if eight operators cannot reproduce their decisions,
  attested SDK evaluators over facts replace the operators.
- Evaluators receive the arm's facts (`Observation.facts`).

## Limits

- A fact is what the host reports. A reader checks that facts, decisions,
  issues and outcomes agree. It cannot check that a fact is what the system of
  record held: a host that reports a hold it never made is believed, and so is
  a host that leaves a hold out. The forgery `omitted-fact-is-attested` in the
  vectors is accepted for that reason.
- Facts recorded outside an operation inside a gather follow execution timing,
  as marks and notes do. A system of record reports deterministically from
  inside its operations.
- Two operators do not yet express the four `v2` profiles: those need at least
  matching a claim against the latest earlier fact, windows and control versus
  treatment relations.
