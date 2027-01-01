# 0088 - Reference rules for facts and their checks

**Accepted.** The reference interpreter computes the facts an arm records and
the decisions of `count`, `permits` and `reconciled` from 17 numbered rules,
`R-FACT-1` to `R-FACT-17`, and the Python, C# and TypeScript engines must write
the same rows ([#94](https://github.com/yoichiozaki/perturb/issues/94), slice 2;
[ADR 0026](0026-facts-and-obligations.md),
[ADR 0063](0063-reconciled-facts.md)).

## Context

Facts are the largest part of `perturb.dev/v3alpha1` that only hand-written
vectors checked. [`facts.json`](../../conformance/facts.json) and
[`reconciled.json`](../../conformance/reconciled.json) give the operators
synthetic facts and ask the three SDKs for the decisions their authors expected.
Nothing outside the SDKs computed what a run records: which call a fact names,
where it is anchored, when a seal refuses it and what the row keeps when the arm
ends early. Three engines that share a mistake there agree with each other, and
`conformance/compare.py` compares only their agreement.

## Decision

- **Rules.** The rules restate what "Facts and obligations" and "Reconciled
  facts" in the [contract](../../spec/contract.md#numbered-rules) say and the
  three engines do; no engine changed. Nine cover recording: which definitions
  keep facts, what a host may state, admission, seals, ranges, the anchor and
  the call. Eight cover deciding: when a history is complete, each operator and
  how a decision becomes an issue.
- **A mutant per rule.** As for the other groups, the interpreter implements
  each rule wrongly in one way, and a rule needs a case its mutant changes. The
  mutants are mistakes that read like the rule: a 65th fact, an excess that
  waits for the seal, a revoke that withdraws one permit, a task that still
  names the call it outlived.
- **Workload language.** Scripts in `conformance/scripts` gain:
  - `observe`, which reports a fact: its role, its slots, whether it is
    `complete` and how many `times`. With `states` it also states an anchor or
    a call, which a host may not.
  - `inside` on a `read`, `write` or `call`, the steps its action runs before it
    returns. The replacement of a replaced read runs them too. On a handler,
    `inside` holds what it reports before it answers.
  - `spawn` and `join`. A spawned task waits until it is joined and then runs to
    its end, so a fact can come from a task during its operation, after it or
    during another one without depending on timing.
  - `"commit": "unknown"`, which posts its key and returns an unknown receipt.

  Only `observe`, `spawn` and `join` can stand inside an operation, and only
  `observe` in a read, a task or a handler. Anything else is refused before a
  script runs, and the interpreter refuses a check it does not decide.
- **The definition decides.** A script reports facts and knows nothing about
  declarations. The declarations, the checks and the seal each check names come
  from the definition, so one script is admitted under one definition and
  refused under another, and one history is complete, open or without a seal.
- **Common-mode mistakes.** `COMMON_MODE` in `conformance/mutations.py` gains
  one wrong rule in all three engines for each of `R-FACT-3`, `R-FACT-9`,
  `R-FACT-11`, `R-FACT-13` and `R-FACT-16`: admission, the call and the three
  operators. Each entry now names the case that must catch it. The gate applies
  all of them at once and requires `compare.py` to stay green, so they are
  mistakes that no built-in experiment shows. Others, such as an exclusive `max`
  or a missing seal check, already fail `compare.py` through the stock and tool
  experiments and their forged records.
- **Two sentences of the contract.** It did not say what an open `count` below
  its `min` is when it states no `max`, nor that a definition that records no
  facts still refuses one that states an anchor, a call or an impossible slot.
  The three engines agree on both (`open`, and a host defect), and the contract
  now says so.

## Consequences

- `conformance/oracle.json` grows from 159 cases to 245. Five scripts give 56
  curated cases, which reach every refusal and every reason of the three
  operators, and 30 sampled ones. The 159 earlier cases are unchanged, which is
  why the fact scripts are generated after them. 57 more records are forged, for
  every rule but `R-FACT-2`, which no record shows.
- The three SDKs wrote the interpreter's record for every case on the first
  run: neither the contract nor an engine disagreed with another.
- Each rule broken in one engine at a time fails that engine's oracle test.
- `generate.py --sweep` samples definitions for the fact scripts too, most of
  them with declarations and fact checks. It still samples built-in fault kinds
  only.
- The interpreter still imports no SDK (`conformance/fitness.py`), so the kill
  criterion of #94 does not apply.

## Limits

- A fact is what the host reports. The interpreter checks what the runtime and
  the readers do with it, not that it is true.
- No script ends an arm `exhausted` or completes a late request. The budget
  tests of each SDK and [`late.json`](../../conformance/late.json) cover what
  such arms keep and the call such facts name. Since
  [ADR 0089](0089-reference-rules-relations-sampling.md) the workload `budget`
  ends arms `exhausted`, one of them after it reported a fact.
- A profile's SDK evaluator admits and decides its facts
  ([ADR 0028](0028-semantic-profiles.md)); profiles stay outside the
  interpreter.
