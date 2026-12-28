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

## Limits

- The TypeScript engine has no command line yet, so `conformance/compare.py`
  does not replay its records and `conformance/mutations.py` has no TypeScript
  controls; the vectors are its only differential check until the next slice.
  The runs, forgeries, pools and comparisons of `sampling.json` and the cases
  of `relations.json` need the built-in targets, which come with the command
  line.
- Host work that ignores `session.signal` keeps running after an arm is
  abandoned; the record is still correct, but the process holds the work until
  it settles.
- The package is not published.
