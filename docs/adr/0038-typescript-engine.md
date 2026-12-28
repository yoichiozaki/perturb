# 0038 - A third native engine: TypeScript

**Accepted.** Perturb gains a native TypeScript engine in `typescript/`, beside
the Python and C# ones, under the rules of [ADR 0001](0001-runtime.md): its own
implementation of the language-neutral contract, no bridge to another runtime,
and the same conformance vectors as the other two. It ships in slices. The
first holds the experiment model, the engine and the record reader; every
feature that a later slice adds is refused with an error that names the
roadmap, never ignored.

## Context

Many agents run on Node.js: the OpenAI and Azure OpenAI SDKs, the Model Context
Protocol SDK, the Agent2Agent SDK and several agent frameworks are written in
TypeScript first. A team that builds such an agent could only test it with
Perturb by moving the agent behind an HTTP boundary that a Python or C# host
drives, which loses native cancellation, the stack and the commit evidence that
`session.write` gives. ADR 0001 rejected a shared native core and a sidecar for
the same reasons, so a third language gets a third engine.

A third engine is a third chance for a rule to drift. The reference interpreter
([ADR 0029](0029-reference-interpreter.md)) already computes every numbered
rule without any SDK, so a new engine can be held to it from its first commit,
and a slice is done only when its vectors pass.

## Decision

- **Package.** `typescript/` is the npm package `perturb-agents` (the name the
  2.0 roadmap reserves for Python, [#41](https://github.com/yoichiozaki/perturb/issues/41)),
  an ES module for Node.js 22 or later. It stays `private` until the owner
  reserves the name and sets up provenance. It has no runtime dependency; it
  builds with exactly the TypeScript compiler and the Node.js types that its
  lock file pins, and `npm ci --ignore-scripts` installs them, so no package
  runs code at install time.
- **Layers.** `model.ts` holds the definitions, the strict JSON decoder and the
  validators and imports nothing of the engine; `engine.ts` holds sessions,
  scheduling and runs and imports the model; `reader.ts` verifies records and
  imports both; `index.ts` names each export. `conformance/fitness.py` checks
  the layers, the dependency rules and the lock file, and snapshots the
  compiled declarations of every export into `conformance/api.json`, so a
  changed signature needs the same review as in the other SDKs.
- **Semantics by vector.** The engine runs the shared vectors as data: the
  reference interpreter's cases and forgeries (`oracle.json`) and its sampled
  sweep, `attempts.json`, `fault-pairs.json`, `commit-binding.json`, the
  frozen `v1alpha1` and `v1` corpus, `assurance.json`, `phases.json`, and the
  definitions of `sampling.json` and `relations.json`.
  `conformance/generate.py` runs the TypeScript oracle suite beside the other
  two, so the 10,000-case sweep in every full qualification covers three
  engines.
- **Cancellation.** JavaScript cannot cancel a promise, and no exception
  escapes a catch-all. A stop is latched: `session.stop()` throws
  `ExperimentStopped`, and the session raises it again when the arm finishes,
  so a framework that swallows it cannot turn an aborted arm into a pass. A
  deadline or the caller's `AbortSignal` rejects every wait the engine owns
  (gather turns, the operation lock, deferral delays) and aborts
  `session.signal`, which host code passes to its own I/O; after a one-second
  grace the arm is abandoned and reported as Aborted, as in the other SDKs.
  Caller cancellation rejects `run` with the signal's reason.
- **Determinism.** One module-level `AsyncLocalStorage` maps each session to
  its scope: the arm, the gather member and whether the code runs in a spawned
  child. Sessions stay independent because each reads only its own entry, and
  the storage is not created per session: before Node.js 24 every storage ever
  created slows each later asynchronous step, so one per session made a long
  sweep quadratic. Gather members start in
  index order and take turns at each operation exactly as the reference does
  (R-GATHER-1 to R-GATHER-3), so a record is byte-identical to Python's and
  C#'s for the same definition and seed.
- **Strict input.** The decoder refuses duplicate keys, a byte order mark,
  non-finite numbers, integers beyond ±(2^53 − 1), trailing data and nesting
  deeper than 512, and keeps a number with a fraction or an exponent distinct
  from an integer, as the other readers do. Every integer the contract allows
  is far smaller, so the bound refuses only forgeries: a larger literal would
  round, or become `Infinity`, which `JSON.stringify` writes as `null`.
  `__proto__` is an ordinary key. Manifest values pass the same credential
  checks.

## Slice 1

Supported: `perturb.dev/v1alpha1`, `v1` and `v3alpha1` definitions and records
without facts, profiles, domains or timed events; the built-in faults except
`outage`; the `committed`, `agrees`, `changed`, `max`, `min`, `require`,
`before`, `within` and `evaluator` checks; custom fault kinds; phases and
interventions; `sampling`, `tolerance` and `confidence` with the recorded
assurance; `spawn`, `gather`, `read`, `call`, `write`, `mark`, `note` and
`expose`.

Refused until a later slice: facts and the `count` and `permits` checks,
profiles and `attested` checks, failure domains, `outage` and the virtual
clock, the adapter port and `instrument`, exploration, the command line,
`compare`, and the adapters. Each refusal is a `ValidationError` or an error
that names the TypeScript track of the roadmap.

## Slice 2

- **Command line.** `src/cli.ts` is the package's `perturb` command with
  `validate`, `run`, `replay` and `report`, the options of the Python command
  line (`--variant`, `--dry-run`, `--stop-file`, `--manifest`, `--seed`,
  `--out`) and its exit codes. Arguments are read as the Python command line
  reads them: an option given twice is refused, except `--manifest`, and
  `--seed` takes only a decimal integer. `init`, `compare`, `pool`, `explore`,
  `verify-search` and `semantic` are refused with exit 2 and a message that
  names the roadmap.
- **Built-in targets.** `src/targets.ts` ports the simulations of
  `perturb.scenarios` that need no facts or domains: `refund`, `rag`,
  `grounded-policy`, `finance`, `team`, `cart`, `inflight`, `inflight-retry`
  and `outage`. The outage target's stand-in model misreads a trial when the
  first four bytes of SHA-256 of `outage:{seed}:{number}`, read big-endian,
  are a multiple of ten, as in Python and C#. `stock`, `reconcile` and the
  versioned targets are refused until slice 3.
- **Files as Python writes them.** `src/report.ts` writes `run.json`,
  `stats.json`, `junit.xml` and `report.html`. Its JSON writer copies Python's
  `json.dumps`: a float in Python's `repr` (`1.0`, `1e-05`, `1e+16`), every
  character outside printable ASCII as a lowercase `\uXXXX` escape, and
  Python's separators, so the bytes match rather than only the parsed values.
  Like Python's text mode, it writes each file, and the command line prints
  each line, with the platform's line endings, so on one platform the files
  are Python's bytes apart from the manifest; `compare.py` checks them.
  The Wilson interval uses the same z constant and steps and agrees to the last
  digit. The HTML template is the Python package's `report.html`, which the
  build copies next to the compiled module, as the C# build embeds it.
- **Layers.** `targets` and `report` import the model and the engine; `cli`
  imports every layer; `conformance/fitness.py` checks the graph and adds the
  new exports to `conformance/api.json`.
- **Three command lines.** `conformance/compare.py` runs every definition that
  TypeScript supports in the Python, C# and TypeScript command lines, requires
  the same records and statistics, and replays each runtime's records on the
  other two. Pools, comparisons, explorations, facts, profiles and domains
  stay between Python and C# until their slice.
- **Mutation controls.** `conformance/mutations.py --part typescript` applies
  18 wrong rules, one at a time, to a scratch copy of the package, which must
  still build and must fail its suite. The package compiles with
  `noUnusedLocals` and `noUnusedParameters`, so each mutant keeps the symbol
  it disables referenced. The CI's `compare` job runs them after
  `compare.py`.

## Slice 3a: facts

- **Facts and the fact checks.** `src/obligations.ts` ports
  `perturb.obligations`: `Fact`, `Decision`, the admission rules and the two
  closed operators, `count` and `permits` ([ADR 0026](0026-facts-and-obligations.md)).
  The model parses a `v3alpha1` definition's `facts` declarations and its
  `count` and `permits` checks and binds them as the other two do; earlier
  versions refuse them. `session.observe(fact)` reports a fact, and the record
  anchors it after the events recorded so far. A fact the definition does not
  allow ends the arm as Infrastructure Error even when the host swallows the
  error, and a definition without declarations records none. A row that ended
  without a decision keeps no facts, as it keeps no metrics.
- **Reader.** Each recorded fact is admitted as the runtime admits it, with
  anchors that never decrease or pass the row's events; a terminal row with
  facts is refused; every decision is recomputed from the facts and must match
  the recorded one, and the verdict is then recomputed with those decisions.
- **Target and text.** `stock` joins the built-in targets. The explanation of
  a failed fact check names the rule and the facts it decided at (`permits hold
  by unit, release per subject, closed by ledger: exhausted at fact 3 (hold),
  after fact 2 (hold)`), and `replay` prints each fact and decision, as the
  Python command line does.
- **`--seed`.** The command line used to rebuild the experiment field by field
  to change its seed, so a new field could be dropped without an error. The
  model now copies itself (`withSeed`, internal), and the command line calls
  it.
- **Layers.** `obligations` imports only the model; the engine, reader,
  targets, report and command line import it. `index.ts` exports `Fact`,
  `Decision`, `Declaration`, `FactSlots`, `FactCheckFields` and `Slot`.
- **Three command lines.** `verify_facts` in `conformance/compare.py` runs the
  `stock` runs of `facts.json`, their replays and dry runs, and its forgeries in
  the three command lines; its exploration stays between Python and C# until
  slice 4.

## Consequences

- Slice 1 passes 526 tests in about 2.3 s: the 117 oracle cases and their 70
  forgeries, the refund golden sequence, the attempt, fault-pair,
  commit-binding and corpus vectors, the 34 assurance cases, the 27 phase
  cases (12 refused, each accepted in v1 as the negative control), the
  sampling and relation definitions, engine tests for each outcome,
  cancellation path and refusal, and the README's example, which must find the
  second refund and match the file it runs. A 1,000-case sweep (626
  forgeries) passed in 1.8 s.
- Negative controls, each applied to the engine alone: drawing R-SCHED-5's
  sample from a different hash, resuming deferred gather members last in,
  first out instead of first in, first out (R-GATHER-3), ending R-SCHED-4's
  window one call early, skipping record verification (58 tests fail),
  skipping the run verdict check (6 fail), calling one distinct outcome
  uniform no longer (2 fail) and not refusing phase conflicts (12 fail). Each
  made the suite fail. Two single-line mutations of the reader were masked by
  a second check of the same rule, which is the intended redundancy.
- `scripts/qualify.py` builds and tests the engine in the `checks` job and in
  `--quick`; the hosted CI sets up Node.js 22 there, and a `node-versions` job
  runs the suite on Node.js 24 and 26. `scripts/workflows.py` requires the
  Node.js setup in exactly the jobs that run these gates.
- The API snapshot only adds the `typescript` key.
- `conformance/fitness.py` allows one `AsyncLocalStorage`, created at module
  level; a storage per session is refused. The 10,000-case sweep takes 17 s on
  Node.js 22.23.2 with one storage and stalls past 90 s with one per session.
- Slice 2 adds 50 tests (576 in about 2.3 s). On the six definitions at the top of
  `experiments/`, both variants, the TypeScript command line writes the
  `run.json`, `stats.json`, `junit.xml` and `report.html` that the Python one
  writes, apart from the manifest that names the runtime, and prints the same
  summary, dry run and replay; each replays the other's
  record. The 7 runs of `sampling.json` give the same records, its 14
  forgeries are refused alike, and the 35 attempt vectors give the same
  replays and reports. Each of the 18 mutation controls fails the suite, and
  the 18 run in about a minute.
- Slice 3a adds 115 tests (691 in about 2.3 s): the 32 operator, 13
  admission and 31 invalid-definition vectors of `facts.json`, its 4 `stock`
  runs and 30 forgeries, and tests of `observe`, the round trip and the
  command line's text. On `experiments/stock/hold.json` and `hold-v1.json`,
  both variants, the TypeScript command line writes Python's four files byte
  for byte apart from the manifest and prints the same summary, dry run and
  replay. Fifteen fact mutation controls join the 18; the 33 run in 58 s.
- Comparing the dry runs in three command lines found that the .NET command
  line printed a `count` or `permits` check without its fields and a
  `committed` check without its operation. It now prints every field in
  Python's order and form.

## Limits

- `conformance/compare.py` covers TypeScript only for the definitions its
  engine supports; pools, comparisons, explorations, profiles and domains are
  compared between Python and C# alone until their slice.
- Host work that ignores `session.signal` keeps running after an arm is
  abandoned; the record is still correct, but the process holds the work until
  it settles.
- The package is not published.
