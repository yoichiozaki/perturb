# TypeScript review log

The [TypeScript track](../../ROADMAP.md#typescript--a-third-native-engine) adds a third native engine ([ADR 0038](../adr/0038-typescript-engine.md)). Each slice records its decisions, measurements, findings, review, negative controls, open risks, commands and qualification here.

## Slice 1: the core engine

**Decisions.**
- The package is `typescript/`, the private npm package `perturb-agents`, an ES module for Node.js 22 or later with no runtime dependency. It builds with TypeScript 7.1.2, the native compiler, and `@types/node` 22.20.8, both pinned exactly; `npm ci --ignore-scripts` installs them from the lock file and no package runs code at install time. The compiler options are strict, with `exactOptionalPropertyTypes`, `noUncheckedIndexedAccess`, `noPropertyAccessFromIndexSignature` and `verbatimModuleSyntax`.
- Three layers, `model`, `engine` and `reader`, each importing only Node.js built-ins and the layers below it, and an `index` that names every export. `conformance/fitness.py` checks them and snapshots the compiled declarations of every export, without private and `@internal` members, into `conformance/api.json` under `typescript`.
- The engine is a port of the Python engine, rule for rule, checked by the shared vectors rather than by reading the code twice. One module-level `AsyncLocalStorage` maps each session to its scope: the arm, the gather member and whether the code runs in a spawned child.
- JavaScript cannot cancel a promise or throw past a catch-all. A stop is latched and raised again when the arm finishes; a deadline or the caller's `AbortSignal` rejects every wait that the engine owns and aborts `session.signal`; after one second of grace the arm is abandoned and recorded as Aborted. Caller cancellation rejects `run` with the signal's reason.
- Metrics are a `ReadonlyMap` inside the engine, so that a metric named `toString` or `__proto__` is an ordinary name; a scenario may return an object or a `Map`.
- The strict JSON decoder refuses duplicate keys, a byte order mark, non-finite numbers, integers beyond ±(2^53 − 1), trailing data and nesting deeper than 512, and marks a number written with a fraction or an exponent, so `1.0` never reads as the integer 1.
- A feature of a later slice is refused: facts and the `count` and `permits` checks, profiles and `attested`, failure domains, `outage` and the virtual clock, the adapter port and `instrument`, exploration, the command line and the adapters.

**Measured.** On the i7-12700K workstation, Node.js 26.15.1:
- `npm test`: 526 tests in 2.3 s. `npm ci` took 2 s and the build under 1 s.
- `qualify.py --quick` passed in 64 s, against 59 s before the engine.
- The TypeScript oracle suite on a 1,000-case sweep from `generate.sweep` (626 forgeries): 1,627 tests in 1.8 s.

**Found while porting.**
- The commit-binding workload must return only the `postings` metric; a second metric changed the record and the vector caught it.
- A test that parsed a definition with a custom kind without declaring the kind was refused, as the other SDKs refuse it.
- `Experiment.parse` requires `seed` in a v1 definition, as the other parsers do; the README example first omitted it and was refused with the list of required fields.

**Review.** A code review of the whole change found one issue, now fixed. The decoder read an integer literal of 309 or more digits as `Infinity`, which `JSON.stringify` writes as `null`. The reader compares the recorded assurance canonically, so a record whose `bound`, `confidence`, `required` or `reason` was null still verified with a huge integer in its place; Python reads the integer exactly and refuses the record. The decoder now refuses an integer beyond ±(2^53 − 1). Every integer that the contract allows is far smaller, so only forgeries are refused. A test forges the assurance both ways, with a huge integer and with `500`; without the fix, it and the decoder test fail. The review found no later-slice feature that the engine accepts, no timer or promise that outlives an arm, and no false statement in the documents.

**Found by CI.** The push run of `93be710` (run 52364590941) passed every job except the Windows and Ubuntu `checks`, which reached the 45-minute limit after the Python (21.9 s) and C# (36 s) sweep suites, and two macOS groups that never got a runner. The TypeScript oracle suite on the 10,000-case sweep had stalled on Node.js 22. The engine created an `AsyncLocalStorage` per session; before Node.js 24 every storage ever created stays registered with `async_hooks` and is visited at each new asynchronous resource, so the cost of a step grew with the number of sessions already run. Locally on Node.js 22.23.2 the suite printed 744 results in its first 10 s and about 100 per 10 s afterwards. Node.js 24 and later keep the context in the asynchronous frame, so the `node-versions` job and the workstation's Node.js 26 did not show it. One module-level storage now maps each session to its scope, so sessions stay independent. The 10,000-case sweep (1,358 forgeries) takes 17 s on Node.js 22.23.2 and 15.8 s on 26.15.1, and the 526 tests pass on both. `conformance/fitness.py` allows only one storage, created at module level, and `node --test` runs with `--test-timeout=60000`, so a test that never settles fails with its name.

**Negative controls.** Each mutation was applied to the engine alone, built and tested, then reverted:
- R-SCHED-5's draw from another hash, R-GATHER-3's deferred members resumed last in, first out, and R-SCHED-4's window ended one call early: the oracle cases fail.
- Record verification skipped: 58 tests fail. The run verdict check skipped: 6 fail.
- One distinct outcome no longer uniform (`distinct < 1`): 2 assurance cases fail.
- Phase conflicts not refused: the 12 refused phase cases fail. Each phase case also runs as v1, which must accept it.
- The README's example with `limit: 2` in its copy: the README test fails.
- `conformance/fitness.py`: a runtime dependency, an import of `./engine.js` from the model, an import of `lodash`, a `require()`, a locked package with an install script, an `export *` in the index and an `AsyncLocalStorage` per session are each refused. A changed signature of `readRecord` in the compiled declarations differs from `api.json`.
- The per-session storage restored on Node.js 22.23.2: the 10,000-case sweep slows from about 74 results a second to about 10 and passes 90 s, against 17 s with the shared storage.
- `scripts/workflows.py`: no Node.js setup, one for every job, one for `checks` alone, and a job named like `checks` that does not run the TypeScript gates are each refused.
- Two single-line mutations of the reader were masked by a second check of the same rule. That redundancy is intended, so whole-function mutations stand in for them.

**Open risks.**
- Without a command line, `conformance/compare.py` does not replay TypeScript records and `conformance/mutations.py` has no TypeScript controls; the shared vectors and the sweep are the only differential checks.
- Host work that ignores `session.signal` keeps running after its arm is abandoned.
- The runs of `sampling.json` and the cases of `relations.json` need the built-in targets, which come with the command line.

**Commands.**

```powershell
npm ci --prefix typescript --ignore-scripts --no-audit --no-fund
npm run --prefix typescript build
npm test --prefix typescript
.\.venv\Scripts\python scripts\qualify.py --quick
.\.venv\Scripts\python scripts\cloud.py
```

**Next acceptance test.** The TypeScript command line runs every built-in definition and writes the records that the Python and C# command lines write, byte for byte, and `compare.py` fails when one TypeScript rule is mutated.
