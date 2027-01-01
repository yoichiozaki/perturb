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

## Slice 2: the command line and the differential gate

**Decisions.**
- `src/cli.ts` is the package's `perturb` command (`bin`) with `validate`, `run`, `replay` and `report` and the Python command line's options, output and exit codes. An option given twice is refused except `--manifest`, as the Python and C# command lines refuse it. `init`, `compare`, `pool`, `explore`, `verify-search` and `semantic` exit 2 with a message that names the roadmap.
- `src/targets.ts` ports the built-in simulations that need no facts or domains. `stock`, `reconcile` and the versioned targets are refused until slice 3.
- `src/report.ts` writes Python's bytes, not only its values: floats in Python's `repr`, `ensure_ascii` escapes, Python's separators and `indent=2` layout, and ElementTree's JUnit serialization. The HTML template is `python/perturb/report.html`, copied into `dist/src` by the build, as the C# build embeds it. Like Python's text mode, it reads the template with universal newlines and writes every file, and every line it prints, with the platform's line endings; it prints paths as `pathlib` writes them, keeping `..`.
- A profile is refused before the checks are read, so a definition with a profile and attested checks gets the slice refusal, as in the other two, rather than an error about an unknown check.
- `conformance/compare.py` takes the command lines per comparison: `THREE` for the definitions the engine supports, `TWO` for pools, comparisons, explorations, facts, profiles and domains. Each record is replayed by every other command line.
- `conformance/mutations.py --part typescript` copies the package without `dist`, with `node_modules`, and the shared vectors into a scratch folder; the baseline must pass, and each mutant must build and make `node --test` exit 1 with a `not ok` line. The CI's `compare` job runs it after `compare.py`, so the Node.js setup now covers `compare` too, and `scripts/workflows.py` requires exactly that.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `npm test`: 576 tests in 2.3 s, 50 more than slice 1.
- Against the Python command line, on the six definitions at the top of `experiments/` and both variants: the same `run.json`, `stats.json`, `junit.xml` and `report.html`, byte for byte with CRLF line endings apart from the manifest, the same summary, dry run and replay, and each command line replays the other's record. `compare()` with the three command lines on these twelve runs and the two of `attempts/inflight.json` took 23 s locally and found the same bytes. The `attempts` and `outage` definitions agree too.
- `sampling.json`: the 7 runs give the same records and the 14 forgeries are refused alike. The 35 attempt vectors give the same replays and reports.
- `mutations.py --part typescript`: 18 of 18 caught in 57 s, building the package 19 times.

**Found while porting.**
- The first three mutants did not compile: the package builds with `noUnusedLocals` and `noUnusedParameters`, so deleting the only use of a parameter, a function or a private method is a build error, not a wrong rule. Each mutant now keeps the symbol referenced (`agent === ""`, `void verdict`, `void this.refusePhases`), and `check_typescript` asserts that every mutant builds, so a mutant can never count as caught by a compiler error.
- Adding `bin` to `package.json` changes the lock file's root entry; `npm install --package-lock-only --ignore-scripts` added only those three lines.

**Review.** A code review of the slice, which ran both command lines, found four divergences from Python, now fixed:
- On Windows, Python writes `stats.json`, `junit.xml` and `report.html` with CRLF, as text mode does, and the TypeScript writer wrote LF. `compare.py` compared parsed files, so it did not notice. The writer now uses the platform's line endings and reads the template with universal newlines, and `compare()` now requires the Python and TypeScript files to be the same bytes apart from the manifest, on each of the three systems.
- Python and .NET print with CRLF on Windows; the TypeScript command line printed LF. It now prints, and writes errors, with the platform's line endings, and the tests split its output at `EOL`.
- `--stop-file ""` stopped the Python run, because `Path("")` is the current folder, and not the TypeScript one. TypeScript then followed Python, a folder included. C# refused the empty path and ignored a folder; that divergence between the two published command lines was [#46](https://github.com/yoichiozaki/perturb/issues/46). Since #46 all three refuse an empty path as a usage error (exit 2) and stop on a folder.
- Node's `join` and `normalize` removed `..` from printed paths, which `pathlib` keeps, in `Valid:` lines and the report path. The command line now writes paths as `str(pathlib.Path(...))` does, as Python printed them for the tested paths.

The review found no wrong rule in the targets, the statistics, the JSON escaping or the JUnit layout, and no gap in `compare.py`'s three-way replay, `check_typescript` or the Node.js wiring. It also found that the README and the roadmap said `compare.py` runs every built-in definition in three command lines; they now say every definition the engine supports.

**Negative controls.** The 18 mutation controls, each caught by the suite:
- Engine: a fault meant for one agent applied to every agent, a fault that ignores its `after` mark, R-SCHED-4's window one call short, R-SCHED-5's draw from another index, deferred gather members resumed last in, first out, one distinct outcome no longer uniform.
- Reader: a trial's verdict not recomputed from its evidence, the recorded run verdict not compared, a missing or extra assurance accepted.
- Model: phase conflicts not refused in `v3alpha1`, a JSON integer beyond ±(2^53 − 1) accepted.
- Report: an integral float written as `1.` rather than `1.0`, every run counted as at most one distinct outcome.
- Targets: the stand-in model misreading another tenth of the trials, the broken refund agent sending the idempotency key, the grounded-policy target recording every delivered snippet as matching its source without comparing them.
- Command line: the dry run without a fault's `after` mark, a stop file ignored.
- The review's fixes, each reverted alone on Windows: files written with LF (2 tests fail), output printed with LF (4), an empty stop file not treated as the current folder (1), and `..` collapsed in the `Valid:` line or the report path (1 each).
- `scripts/workflows.py`: Node.js set up only for `checks`, or for every job, is refused now that `compare` runs the TypeScript gates.

**Open risks.**
- Pools, comparisons, explorations, facts, profiles and domains are compared between Python and C# alone until their slice.
- The package is not published, so `bin` is exercised from a clone (`node typescript/dist/src/cli.js`) and by `npm install <path>`.

**Commands.**

```powershell
npm ci --prefix typescript --ignore-scripts --no-audit --no-fund
npm run --prefix typescript build
npm test --prefix typescript
node typescript/dist/src/cli.js run experiments/refund.json --variant broken --out out/refund
.\.venv\Scripts\python conformance\mutations.py --part typescript
.\.venv\Scripts\python scripts\qualify.py --quick
.\.venv\Scripts\python scripts\cloud.py    # compare.py needs the Release CLI and runs in the cloud
```

**Next acceptance test.** The TypeScript engine runs `facts.json`, `outage.json` and `profiles.json` with the results the other two record, `compare.py` runs its facts, outage and profile checks in three command lines, and a mutated fact rule fails the TypeScript suite.

## Slice 3a: facts

**Decisions.**
- `src/obligations.ts` ports `perturb.obligations` for definitions without a profile: `Fact`, `Decision`, `admit`, the `count` and `permits` operators, `decide`, and the reader's `readFacts` and `readDecisions`. It imports only the model; the engine, reader, targets, report and command line import it, and `conformance/fitness.py` holds that graph.
- `Session.observe` follows Python step for step: a fact with an anchor or outside the record's bounds is refused, a definition without declarations records nothing, and any refusal latches Infrastructure Error, so a host that swallows the error still loses the arm. The run loop keeps facts and decisions only in a row that reached a decision.
- The reader admits recorded facts in order with non-decreasing anchors, refuses facts in a terminal row, recomputes the decisions and requires the recorded ones, then recomputes the verdict with them.
- The command line rebuilt `Experiment` argument by argument for `--seed`, so a field added to the model, such as `facts`, could be lost without an error. `Experiment.withSeed` (internal) copies the model instead.
- `compare.py`'s `verify_facts` uses `THREE` for the stock runs, replays, dry runs and forgeries; its exploration stays in `TWO` until slice 4.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 691 tests in 2.3 s, 115 more than slice 2: the 32 operator, 13 admission and 31 invalid-definition vectors of `facts.json`, its 4 `stock` runs and 30 forgeries, 4 tests of `observe` and the round trip, and one of the command line's text.
- Against the Python command line, on `experiments/stock/hold.json` and `hold-v1.json`, both variants: the same four files byte for byte apart from the manifest, the same summary, dry run and replay.
- `verify_facts` with the three command lines: passed in 27 s.
- `mutations.py --part typescript --jobs 2`: 33 of 33 caught in 58 s.

**Found while porting.** Comparing the dry runs of the three command lines found that the .NET dry run listed only nine of a check's fields: it printed `permits {}`, `count {}` and a `committed` check without its operation. It now prints every field in Python's order, lists as `json.dumps` writes them; a .NET test pins the `stock` dry run, and dropping `role` from the list fails it.

**Negative controls.** The 15 fact mutation controls, each caught by the suite:
- Operators: a count excess one fact late, a revoke that keeps the permits, a use with no permit left accepted, an incomplete seal treated as complete.
- Admission and reading: a fact after the seal that closes it admitted, decreasing anchors accepted, a count whose min exceeds its max accepted.
- Engine: every fact check passing, a definition without declarations recording facts, facts anchored at 0.
- Reader: a terminal row with facts accepted, recorded decisions not compared.
- Text: an explanation without the fact it decided after, a replay that prints the empty slots.
- Target: the fixed ledger holding past the last unit.

**Review.** A code review of the slice compared the TypeScript and Python command lines beyond the vectors and found no divergence: five more definitions (an unreported seal that leaves decisions open with `missing-1`, `permits` with `revoke` and `scope`, `count` per two slots with `max 0`, and `fail` faults on `hold` and on `release` beside the deferral), both variants, gave the same `run.json` bytes, replay and dry run; facts reported from a deferred, gathered write agreed; 26 hand-edited records (null or integer `passed`, incomplete facts and seals, anchors that decrease or pass the events, missing or extra keys, a float slot, terminal rows with and without facts) got the same exit code from both readers; `report` wrote the same four files. It found one defect, in the new .NET test: it replaced the process-wide `Console.Out` while other test classes ran in parallel. The test now runs in the `ProcessEnvironment` collection, which runs alone.

**Open risks.**
- `CliTests.LegacyRecordsAndDefinitionsRemainUsable` still replaces `Console.Out` in a parallel collection, as it did before this slice; a test that prints at the same moment could reach its writer.
- Pools, comparisons, explorations, profiles and domains are compared between Python and C# alone until their slice.

**Commands.**

```powershell
npm run --prefix typescript build
npm test --prefix typescript
node typescript/dist/src/cli.js run experiments/stock/hold.json --variant broken --out out/stock
node typescript/dist/src/cli.js replay out/stock/run.json
.\.venv\Scripts\python conformance\mutations.py --part typescript --jobs 2
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript engine runs `outage.json` and `profiles.json` with the results the other two record, `compare.py` runs its outage and profile checks in three command lines, and a mutated domain or profile rule fails the TypeScript suite.

## Slice 3b: domains, outages and the virtual clock

**Decisions.**
- The model ports `Fault._outage`, `Domain`, the `domains` section and its binding, `timed`, the canonical form with `domains` last, and the binding rule that each domain member is a registered operation. The deadline check skips an outage's `ms`, which is virtual. Entries are checked in the order the file writes them, as Python checks them (see the review below).
- `Schedule` returns each transition as `[kind, rule index, time]` in the order it is recorded: `opening`, `marked` (ends, then begins), `entering` (ends, then begins), `covering`, `struck`, `due` (earliest time, then lowest index) and `lapse`. The session records them in its constructor, after a mark, before a call's budget-checked call event, and after the call an outage strikes.
- `Clock.sleep` advances the clock and records each timed release on the way, then yields with `setImmediate`: a microtask alone would let a loop of zero waits starve the real deadline timer, which `asyncio.sleep(0)` does not. A timed delay yields the same way; an untimed delay still waits in real time and advances the clock. The wait's guard uses the session's scope (`executing`, `member`, `forked`) and the tracked children and members, which settle before the code that awaits them resumes.
- A transition never applies a deferral, as in Python and C#: it counts through the mark or call that caused it.
- The reader ports `_attempts`' transition replay line for line, including the call budget that discounts the transitions recorded before a call (`seq - before > 2029`).
- `compare.py`'s `verify_outage` uses `THREE` for both definitions in `experiments/domains`, the runs, replays, dry runs and forgeries of `outage.json`; its exploration stays in `TWO` until slice 4.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 796 tests in 2.7 s, 105 more than slice 3a: the 4 definition, 30 invalid, 1 unrunnable and 14 run vectors of `outage.json`, its 39 forgeries, the exit test with its v1 negative control, 12 tests of the clock and its defects (7 waits that are host defects among them), a deferral that only a release followed, one test of the command line's text, and two of the order in which entries are checked.
- Every forgery of `outage.json` is refused by the TypeScript reader with the message Python's reader gives.
- `verify_outage` with the three command lines: passed in 50 s.
- `mutations.py --part typescript --jobs 2`: 56 of 56 caught in 103 s before the review; its six order controls, run alone, were caught in 23 s.
- `qualify.py --quick`: passed in 68 s.

**Found while porting.**
- Counting a transition as another call's event for a deferral survived the suite. Python and C# catch only the broader control that applies every deferral. The case is reachable: a deferred read resumes when a write defers too, sleeps on the clock inside its operation past an outage's end and completes without a commit, so the write's deferral sees only the release. A test now pins Python's record of that run, and the reader refuses the record that the wrong rule writes.
- No vector ended with a transition, so nothing showed that a completed arm cannot end before the transitions it owes, and dropping that rule survived in all three runtimes. `outage.json` gains the run `after-last-mark`, whose last mark begins an outage, and the forgery `trailing-outage-dropped`, which removes it; each reader refuses it with "A completed arm cannot end before its selected injections", and a control in each runtime that drops the rule is caught.
- The .NET forgery test set a list item to `null` where a vector removes it, so it refused `trailing-outage-dropped` because of the null event even with the rule dropped. It now removes the item, as `FactsTests` and `BoundaryTests` do, and the .NET control is caught.
- In CI, the TypeScript mutation gate of slice 2 failed its baseline build on Linux and macOS: `shutil.copytree` followed `node_modules/.bin/tsc`, a relative symlink. Fixed in `06d9ca2` by copying symlinks as symlinks.

**Negative controls.** The 23 outage mutation controls, each caught by the suite:
- Engine: an outage begun a call early, released a call late by its limit, never covering a call, a release that applies a deferral, a timed delay that does not advance the clock, a wait beside a running task allowed, a mark that begins and ends no outage, no transitions before a call, a clock past a day that keeps going, a fractional wait accepted.
- Reader: time that runs backwards, a struck call whose next event is not its outage, a missing transition before a call, a completed arm that ends owing transitions, a delay that advances the clock by nothing, time that passes before a call's injection.
- Model: an outage that begins and ends at one mark, an outage of an undeclared domain, a domain member that is not registered.
- Text and target: an explanation that names no domain, a replay without times, a dry run without the until mark, and the fixed reconcile agent backing off without doubling.

Six more controls come from the review: the decoder that records no key order, `ordered` that records none, and the manifest check, the domains, the reader's manifest and its metrics each iterated in JavaScript's order.

**Review.** A code review ran 28 more command lines in Python and TypeScript. Six hand-made definitions (overlapping outages, a delay that an outage releases, ties at one time, a struck call with a delay, a long fixed run and an outage that ends with the window) wrote the same four files apart from the manifest, and their replays, dry runs and four hand-made forgeries agreed. Every mutation target occurs once. It found one divergence. The decoder built plain objects, and JavaScript lists keys that look like array indices first, so for `{"payments": ["issue_refund", "issue_refund"], "7": ["notify"]}` TypeScript reported the label error of `7` where Python reports `Domain 'payments' names an operation twice`. Both exit 2, but the message is the contract's. The same order decided which entry the manifest check, the reader's manifest and its metrics refused first. The decoder now records each object's keys as written, `inOrder` iterates in that order (an object the host builds keeps its own), and `--manifest` pairs keep the order given; three tests pin Python's messages for such texts.

**Open risks.**
- Pools, comparisons, explorations and profiles are compared between Python and C# alone until their slice.
- The .NET outage forgery test checks only that `Run.Parse` throws `FormatException`, not why; a forgery refused for another reason passes it, as `trailing-outage-dropped` did.
- A JavaScript object literal has already moved index-like keys first, so a manifest passed to `run` or metrics returned by a scenario can refuse a different first entry from the same Python literal; both refuse.
- Python checks a domain's members before its name, while C# checks the name first and ends the message with a period: `{"7": ["a", "a"]}` gets a different message from each. Both exit 2; unchanged here.

**Commands.**

```powershell
npm run --prefix typescript build
npm test --prefix typescript
node typescript/dist/src/cli.js run experiments/domains/reconcile.json --variant broken --out out/reconcile
node typescript/dist/src/cli.js replay out/reconcile/run.json
.\.venv\Scripts\python conformance\mutations.py --part typescript --jobs 2
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript engine runs `profiles.json` with the results the other two record, `compare.py` runs its profile checks in three command lines, and a mutated profile rule fails the TypeScript suite.

## Slice 3c: semantic profiles

**Decisions.**
- The model ports `_profile_case`: a definition that names `profile` needs `v3alpha1`, a known profile and case, the profile as its target, no facts of its own, the profile's attested checks in order and no others, the one fault that delivers the case, and no `independent` sampling; each refusal has Python's message, in Python's order. `profile` follows `apiVersion` in the canonical form. Binding requires exactly the profile's operations.
- `semantic_refund.ts`, `semantic_policy.ts`, `semantic_authority.ts` and `semantic_proposal.ts` port the four profiles' `checks`, `validate`, `judge` and, but for the proposal, `simulate`. `semantics.ts` ports `_decide` and `_fault` and registers the four at load, so a host cannot add or replace a profile. The registry lives in the model behind `@internal` functions, and `package.json` exports only `.`, so a host cannot reach it. The model imports nothing; the profile interface takes `unknown`.
- `Tape` lives in the engine, not in `semantics.ts`, so the profile modules and the registry do not import each other in a cycle; `conformance/fitness.py` declares the six new layers.
- A treatment is decided against the facts of the row before it, which is its trial's control, at run time and in the reader, as in Python and C#.
- The `perturb.dev/v2` envelope (`SemanticPlan`, `SemanticRun`, the `semantic` command) is not ported: ADR 0028 plans to retire it at the release candidate, and each of its cases runs as a profile definition. Its equivalence with the envelope is checked through Python: `verify_profiles` requires the TypeScript records of the 65 cases to equal Python's, and the Python records to decide as the C# `v2` records do.
- `verify_profiles` uses `THREE` for the runs, replays and dry runs, the 65 cases and the forgeries; its exploration, pools and comparisons stay in `TWO` until slices 4 and 6.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 926 tests in 3.0 s, 130 more than slice 3b: 65 equivalence rows, 6 definitions, 17 invalid definitions, 5 runs, 22 forgeries, the pairing forgery, the explanation, the negative-control host, the operations refusal, an arm whose facts do not bind, the target refusals, the proposal host's 2 runs, its run-time pairing and forgery, 4 direct tests of the binding rules, and one test of the command line's text; an obsolete refusal test was removed.
- Python against TypeScript, serially, without .NET: the 5 runs write the same four files apart from the manifest and print the same replays and dry runs; the 22 forgeries get the same exit code, standard output and message; the 65 cases write the same four files (37 s). The .NET command line prints the same dry runs for the 5 runs.
- The new TypeScript profile controls, run alone, serially: 22 of 22 caught in about 4 s each.
- `qualify.py --quick`: passed in 73 s.

**Found while porting.**
- Five controls survived at first. Pairing a treatment with the first control instead of its own survived at run time, because every built-in simulation's controls report the same facts; a proposal host that proposes a different unit in each trial now pins it. Removing the evaluator's refusal of policy evidence outside the selected search, an authority plan outside the selected handoff, an authority observation at an event that is not its call, or a complete authority ledger whose postings contradict the commits survived too, and Python's `test_profiles.py` and semantic tests passed with any of the four removed (measured on a scratch copy). `profiles.json` gains `evidence-unbound`, `plan-unbound`, `dispatch-at-injection` and `commit-dropped`, each of which breaks one binding and leaves the decisions as recorded, so only that rule can refuse it: with the rule removed, Python's command line accepts each as the recorded violation. Five controls each in Python and C# remove one of the four rules or the refund availability rule; each is caught, the C# ones by exactly their forgery in `ProfileTests`.
- Three first drafts of TypeScript controls did not compile: a removed `observe` left an unused parameter, a removed `sameFault` left an unused function, and `&& false` made a block unreachable, so the compiler dropped the narrowing of `this.profile`. Each control now keeps its symbols referenced and compiles.
- Two older TypeScript controls no longer matched their lines, which this slice changed (`verdict` takes the control, and `observe` keeps facts for a profile); both are retargeted and caught.
- In CI, every `mutations-dotnet` shard of `f2e2f1c` failed its baseline because the oracle count did not include the two outage rows of slice 3b; `12027b6` fixed it, and this slice adds its four forgeries (578).

**Negative controls.** The 22 profile controls, each caught by the suite:
- Model: the proposal profile unknown, the checks compared as a set, any one fault accepted, another target accepted, any operations accepted, `independent` sampling accepted.
- Evaluator: the delivery rule removed, and skipped for the proposal; each of the five binding rules removed; the `post-count` override removed; the policy truth match that ignores the role; the authority scope compared by actor and unit alone.
- Engine and reader: a treatment paired with the first control, at run time and when read; a tape that reports nothing; a row calling another operation accepted; an attested check decided as another kind; an explanation that names no profile.

**Review.** A code review compared `decide`, the four profile modules, `profileCase`, the operations check, the run-time and reader pairing, `Tape` and the reader's profile checks with Python line by line, including which check refuses first. It ran every case of `refund.v1`, `policy.v1` and `authority.v1`, both variants and two trials, in the Python and TypeScript command lines (same exit codes, output, messages and records apart from the manifest, and the same replays), replayed every forgery of `profiles.json` in both, confirmed that each of the four new forgeries is refused for the binding it targets, checked that each of the 84 TypeScript controls targets text that occurs once, and compiled each new or changed replacement under the strict configuration. It found no divergence. The .NET command line refuses the four new forgeries too, with the same messages ending in a period, and `ProfileTests` passes them.

**Open risks.**
- Pools, comparisons and explorations are compared between Python and C# alone until their slice.
- The equivalence of a profile run with its `v2` record is checked in TypeScript only through Python's records.
- The .NET reader ends each profile refusal with a period, as its other messages do; the exit code is the same.

**Commands.**

```powershell
npm run --prefix typescript build
npm test --prefix typescript
node typescript/dist/src/cli.js run experiments/profiles/refund-stale.json --variant broken --out out/profile
node typescript/dist/src/cli.js replay out/profile/run.json
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript engine explores the definitions that `boundary.json` covers with the frontiers the other two record, `verify-search` refuses its forgeries in three command lines, and a mutated search rule fails the TypeScript suite.

## Slice 4a: exploration and the port

**Decisions.**
- `exploration.ts` ports `exploration.py` whole, in the model, engine and obligations layer it needs; the reader and the writer import it. `conformance/fitness.py` declares the layer, and `api.json` adds the exploration classes, `Port`, `explore`, `readExploration`, `reportExploration` and `session.instrument`.
- The engine keeps the facts of each call event (gather membership, commit, offers filtered to the registered interventions) by the event's sequence number, as Python's `_Facts` and C#'s `CallFacts` do; `runArms` returns them for each row, and `run` keeps its signature.
- `Search` steps its proposal generator with `next()` by hand: a `for...of` loop would close the generator when `next()` returns a proposal, and the search would end after one candidate.
- A fault set is keyed by the JSON of all thirteen fields of its faults, sorted and deduplicated, which is what Python's `frozenset` of dataclasses compares.
- The reader compares the rebuilt document with the canonical text, so a count written as `9.0` or `true` is refused, as in Python and C#.
- `explore.html` is Python's template, copied into `dist` by the build, as `report.html` is; the mutation gate's scratch tree now copies both.
- `compare.py`'s `explore_all` runs THREE and requires the same lines and files; `across` pairs each command line with the next one's folder, so Python reads .NET's search, .NET TypeScript's and TypeScript Python's.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 1,013 tests in 3.7 s, 87 more than slice 3c: the tests of `test_explore.py`, `test_port.py` and `test_boundary.py` with the shared `explore-varied.json` document, the 45 cases of `boundary.json`, four tests that pin offers and commits differing between arms and two values of one effect, a test that a kind without a handler is not offered, and the command line's `explore` and `verify-search`.
- Python against TypeScript, serially, before `compare.py` ran them: 24 byte-identical explorations (both definitions of `experiments/explore`, the six of `experiments/*.json`, `inflight.json`, `inflight-v1.json` and `stock/hold.json`, both variants, a budget of 4 and a quoted hypothesis), 22 documents verified by the other command line with the same output, exit code and standard error, the 6 boundary searches byte for byte and the 44 boundary cases of the time with the same exit code and message (37 s).
- `compare.py`, run function by function and serially: `verify_search_boundary` 31.1 s, `verify_attempt_exploration` 4.0 s, `verify_explorations` 23.1 s, `verify_facts` 27.6 s, `verify_outage` 53.6 s, all in three command lines; the exploration refusals of `verify_tolerance` and `verify_profiles` were run directly in the three command lines.
- TypeScript exploration controls, serially, about 4.5 s each: 27 candidates in the first round, 15 caught, 4 did not compile, 8 survived; 9 in the second round, all caught.
- `qualify.py --quick`: passed in 79 s.

**Found while porting.**
- Python's `_read_candidate` collected the evidence trial numbers in a set, so a forged `explore.json` with `"trial": [1]` made `verify-search` crash with `TypeError: unhashable type: 'list'` and exit 1, which means a violation. .NET refused it with 2. The forgery `evidence-trial-as-list` holds all three readers to exit 2. The Python test fails without the fix.
- No runtime tested that a kind an adapter offers through the port without a registered handler is dropped at the call. Removing the filter passed Python's `test_port.py`, `test_explore.py` and `test_boundary.py` and C#'s `PortTests` (measured), and the search would list an offer that its own reader refuses. Each runtime gains a test (`a kind without a handler is not offered`) and a control; the Python control fails with an `AssertionError`, the C# one fails exactly the new test.
- No forgery understated only the `exposed` count of an extended candidate, whose exposures the reader checks against all of its arms. `extension-exposed-understated` does; the three readers refuse it with "A candidate's exposures must be the ones its arms show". The C# oracle count is 581 (one boundary row and one port test more).
- Three controls are equivalent for every document a reader can see and are not in the gate. Without the check that each candidate is the next proposal, the reader still refuses any reordering: the swapped candidate marks a later proposal as run, so the search comes up a candidate short ("The search proposes no candidate 9"); the same holds for comparing fault lists by length alone. Counting every unfit placement as incompatible, rather than those that fit from no frontier, changes nothing when an agent's calls come in one order, because a two-fault set is then proposed from one frontier only.
- Four first drafts of controls did not compile because they left a symbol unused (`offers`, `proposal`, `later`, `commits`); each now keeps it referenced.

**Negative controls.** The 24 exploration controls, each caught by the suite:
- Engine and port: offers dropped, offers not filtered by handler, a string accepted as offers, the gather flag never recorded.
- Search: each exposure credited to the first rule, the budget left out of the eligible count, a drained search counting nothing pending, `defer` placed outside a gather, `response_loss` placed at an uncommitted write, a fault's value left out of its key, a site's offers or commit taken from any arm and its gather from any arm, supersets of a finding not skipped, independent sampling and profiles accepted.
- Reader: the control's calls not checked, a call's capability not checked, a stated gather outside one accepted, the control rebuilt from one trial, an extension's later trials or a row's gathers and commits ignored, an extended candidate's `exposed` count not checked.

**Review.** A code review compared `exploration.ts`, the exploration reader, `Facts`, `Port`, `instrument`, `reportExploration` and the command line with Python line by line, including which check refuses first, the key order of the written JSON and integer and float handling, ran the four refused `--depth` values in both command lines (the same refusal and exit 2), and checked that each of the 108 TypeScript controls and the new Python and C# ones targets text that occurs once and that each replacement compiles under the strict configuration; `across` pairs Python with .NET, .NET with TypeScript and TypeScript with Python. It found one divergence. The two readers compared a candidate's evidence trial numbers differently: Python by equality, which counts `1`, `1.0` and `true` as one trial and refused such a document only at its last check, and TypeScript by canonical text, which refused it at once with "Evidence is the arms of one trial". The exit code was 2 in both, so `compare.py` could not see it. Both readers now require each row's trial to be an integer before they compare them, which also replaces the first fix of the crash above; a list, a boolean, a decimal, a null beside a missing trial, a missing trial in both rows and a row that is not an object now get "Expected an integer from 1 to 3" from both, and two different trials "Evidence is the arms of one trial" (seven hand-made documents, the same exit code and message in both).

**Open risks.**
- Pools and comparisons are compared between Python and C# alone until slice 6.
- `incompatible` and the proposal-order check have no distinguishing vector; a definition whose calls change order between frontiers would need one.

**Commands.**

```powershell
npm run --prefix typescript build
npm test --prefix typescript
node typescript/dist/src/cli.js explore experiments/explore/refund.json --variant broken --out out/explore
node typescript/dist/src/cli.js verify-search out/explore/explore.json
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript client for the OpenAI-compatible HTTP API, over `fetch`, writes `explore-model.json` byte for byte and rewrites every case of `truncate.json`, `content-filter.json`, `malformed-arguments.json` and `prompt-filter.json` as the other two do, and a mutated rewrite fails the TypeScript suite.

## Slice 5a: model faults over fetch

**Decisions.**
- `src/fetch.ts` ports `transport.py` without the proposal swap. It is the package subpath `perturb-agents/fetch`, because each Python adapter module has its own `INTERVENTIONS`; the MCP and A2A adapters will be subpaths too. `conformance/fitness.py` declares the layer (`fetch` imports `model` and `engine`), requires the package to export exactly the root and its subpaths, and adds the subpath's declarations to `api.json` with a `fetch.` prefix, as Python's carry their module. The snapshot gained five declarations and changed nothing else.
- The request in flight travels in the engine's one `AsyncLocalStorage`, beside the sessions' scopes, through the internal `carrying` and `carried`. A second storage would bring back the Node.js 22 slowdown that fitness forbids. `carrying` keeps the caller's scopes, so a request made in a gather member is that member's call.
- JSON is read as Python reads it. Numbers that are not safe integers keep their text through `JSON.rawJSON`. Keys compare as a Python dict's do (1, 1.0 and true are one key). Where Python hashes a value, an object or an array is an unreadable body. Text is cut by code points.
- The tests drive the OpenAI SDK for Node.js 7.80.0, the newest release at least seven days old, as `openai` and OpenAI .NET drive the other two. It is a development dependency with no dependencies of its own, installed with `--ignore-scripts`, and no source imports it (`TS_TOOLS`).
- The suite replaces the SDK's default retry backoff with zero, which affects only how long it waits: the SDK still decides whether and how often to retry. Injected statuses already carry `retry-after-ms: 0`. A timeout has no headers, so the SDK waited 0.5 s and more per retry. The fetch suite takes 1.3 s instead of 15 s, which keeps the mutation gate's cost per mutant at that of the other suites.

**Real SDK paths and fixtures that ran.**
- TypeScript, OpenAI SDK for Node.js 7.80.0 over `faultFetch` with a scripted inner `fetch` (no network):
  - `chat.completions.create` and `responses.create`, streamed and not, with `truncate`, `content_filter` and `malformed_arguments`;
  - the SDK's own errors and retries for `rate_limit`, `overloaded` and `timeout`;
  - `prompt_filter` on both APIs;
  - a cut whole body and a cut stream;
  - two requests from gather members;
  - the streamed agent of `conformance/explore-model.json`, explored and written byte for byte.
- TypeScript, the adapter's `fetch` called directly: every case of `truncate.json`, `content-filter.json` and `malformed-arguments.json` under v1 and v3alpha1, `prompt-filter.json`, number preservation, replaced headers, a bodiless status, notes, cancellation and the carried request's negative control.
- Python: `test_rewriting_faults_change_each_response_as_the_conformance_files_say` (32 cases) through `FaultTransport` over `httpx2.MockTransport`, without the `openai` SDK.
- C#: `RewritingFaultsChangeEachResponseAsTheConformanceFilesSay` (32 rows) through `HttpClient` over `FaultHttpHandler` and a scripted handler, without OpenAI .NET.
- Neither the Python nor the .NET SDK-driven adapter suites ran locally; CI's adapter jobs run them.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 1,077 tests in 3.7 s, 64 more than slice 4a; the fetch suite alone takes 1.3 s.
- Differential check of Python's `_rewritten` against TypeScript's `rewritten` on random mutations of the vector bodies, under every rewriting kind:
  - the first run found 6 Python crashes and 1 TypeScript divergence;
  - after the fixes, 4 seeds × 4,347 jobs gave 0 mismatches.
- TypeScript fetch controls, serially, on the fetch suite. In the first round 13 of 20 were caught: 4 did not compile, 3 survived. In the second round all caught, apart from one equivalent control, which was dropped. The two controls of the carried request were caught too.
- `qualify.py --quick`: passed in 95 s.

**Found while porting.**
- Python's `FaultTransport` turned only a `ValueError` from a rewrite into a defect. A streamed chat chunk whose choice index is an object made `_rewritten` raise `TypeError: unhashable type: 'dict'`, which escaped. The scenario caught it and the arm passed, though the fault never acted: six of the differential's random bodies. Any error of a rewrite now ends the arm as Infrastructure Error.
- C# keyed that choice by its JSON text and rewrote the body. `Index` now refuses an object or array index.
- `object-index` in `truncate.json` and `content-filter.json` holds all three SDKs to Infrastructure Error. With either fix reverted, the case fails: Python's treatment passed, and C# failed 1 of 27 rows.
- TypeScript first wrote a Responses `output_index` beyond 2^53 rounded. It now renumbers with `BigInt` and writes the exact integer, as Python does.
- Three controls survived because no test pinned the behaviour, in any SDK for two of them:
  - no vector had a legacy `function_call` in a Chat Completions message or a `custom_tool_call` in a Responses output, so none held an SDK to dropping them. `chat-legacy-call` and `responses-custom-call` now do, in both files, with Python's rewrite checked against the contract's words and then against the C# and TypeScript results;
  - no TypeScript test checked that a cut is recorded applied, so the streamed cut test now runs under v3alpha1 and requires it.
- Dropping the caller's scopes in `carrying` passed the suite. A test now makes two model requests from gather members and requires both to be recorded as gather calls.

**Negative controls.**
- Twenty-one TypeScript controls, 129 in all.
  - Adapter: `prompt_filter` accepted on a request that calls no model API, exploration not offering `prompt_filter`, an abort or a stop reported as not applied rather than unknown, a cut reported as not applied, an unchanged rewrite reported as applied, a real error status not noted, an aborted request noted, a cut keeping the whole body, a bodiless status not refused, a real error rewritten, `content-length` kept, the filtered prompt's status changed, an object accepted where Python hashes, `truncate` keeping no text, a custom tool call or a legacy function call kept, `output_index` not renumbered, a shortened item not marked incomplete, and `cut` failing the call instead of continuing to the response.
  - Engine: `carrying` dropping the caller's scopes, and `within` dropping the carried request.
- Python, three controls run on the rewrite vectors: a rewrite's `TypeError` let escape, `custom_tool_call` not a call, and a legacy function call kept. C#, three controls in the HTTP gate, whose filter now also selects the rewrite theory: the object index accepted, `custom_tool_call` not a call, and a legacy function call kept.
- One candidate is equivalent and not in the gate: which of several continued effects on one request is reported applied. Only v1 lets two act on one request, and v1 records no exposure; v3alpha1 refuses the definition.

**Open risks.**
- On bodies no API writes, the three SDKs still differ in ways no vector pins. C# keys a choice by its JSON text: a null index is choice 0, `1.0` and `1` are two choices, and an array output type or an object `content_index` is rewritten where Python and TypeScript refuse it. C# renumbers an `output_index` only below 2^31. TypeScript equals Python on all of them.
- The Node.js SDK reads a whole body after its retry loop, so a cut body that is not streamed reaches the agent as a `TypeError` where the Python SDK retries. The adapter behaves the same in both; the SDKs differ, and a test states it.
- The proposal swap and the MCP and A2A adapters are not ported.

**Commands.**

```powershell
npm run --prefix typescript build
node --test --test-reporter=spec typescript/dist/test/fetch.test.js
$env:PYTHONPATH='python'; .\.venv-agents\Scripts\python -m pytest integrations/agents/test_adapters.py -q -p no:cacheprovider -k rewriting_faults
dotnet test dotnet\Perturb.Extensions.AI.Tests --filter "FullyQualifiedName~RewritingFaultsChangeEachResponseAsTheConformanceFilesSay"
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript Model Context Protocol wire adapter, over `fetch`, meets every case of `mcp-wire.json` as the other two do, a client of the official TypeScript MCP SDK cannot run a write twice after `session_lost`, and a mutated wire rule fails the TypeScript suite.

## Slice 5b: the MCP wire adapter

**Decisions.**
- `src/mcp.ts` ports `perturb.adapters.mcp` as the subpath `perturb-agents/mcp`: `operations`, `INTERVENTIONS` with `session_lost`, and `wireFetch(session, inner, { commits, fixtures, agent })`, the `fetch` a Streamable HTTP client takes. Fitness declares the layer (`mcp` imports `model` and `engine`), refuses an `mcp` that imports `./fetch.js` or the MCP SDK and a manifest without the subpaths, and the API snapshot gained seven `mcp.` declarations and changed nothing else.
- A request body is read as Python reads its bytes: decoded with `surrogateescape` by hand and parsed by a port of Python's JSON scanner, because `JSON.parse` of a `TextDecoder` result replaces bytes that are not UTF-8, joins an escaped high surrogate with the replacement after it, and hides the earlier values of a repeated property. An integer beyond 2^53 reaches a fixture as `JSON.rawJSON`, and a replace writes a bigint exactly.
- The endpoint follows Python 3.12.16's `urlsplit` and `ipaddress` line by line, then the adapter's steps (ADR 0035). A `fetch` gets the URL as the caller wrote it, while httpx sends a name in ASCII, so a name outside ASCII goes through `domainToASCII`.
- `Response` cannot be built with 101 or 103, so the bodiless statuses are 204, 205 and 304.
- The tests drive the official MCP TypeScript SDK 1.32.3, the newest release at least seven days old (12 days), as the `mcp` package and the C# SDK drive the other two. It is a development dependency, installed with `--ignore-scripts`; its 98 packages come from the npm registry with sha512 integrity and no install script, and `npm install` reported no vulnerability. Its declarations name the DOM's `HeadersInit`, which `@types/node` lacks: `test/globals.d.ts` declares it as the type of `Headers`' first constructor argument, and `skipLibCheck` stays false.
- An adapter's mutants run its own suite (`fetch.test.js`, `mcp.test.js`), which fails whenever the whole suite would; the engine's mutants run every suite. `check_typescript` asserts that each named suite exists, so a renamed file cannot make a mutant look caught.

**Real SDK paths and fixtures that ran.**
- TypeScript, the official MCP SDK 1.32.3: `Client` over `StreamableHTTPClientTransport({ fetch: wireFetch(...) })` against `McpServer` with `WebStandardStreamableHTTPServerTransport`, one per session, in process (no network): `initialize`, two `tools/call` of the write in one session, `terminateSession`, and a read in a new session, with `session_lost` on the first refund. The treatment gets `[404, 404, ["closed", 404], "refunded"]` and the server refunds once, the second refund and the closing DELETE never reaching it; the control gets `["rf-1", "rf-2", "refunded"]` and refunds twice.
- TypeScript, the adapter's `fetch` called directly with a scripted inner `fetch`: the 48 cases of `mcp-wire.json`, the accepted and refused lists of `mcp-tools.json`, the 33 endpoint pairs and 25 refused URLs, `Request`, stream and `Blob` bodies, a held event stream across the loss, bodiless answers, replace fixtures and 18 bodies against Python's reading.
- Python: `_endpoint` and `_tool_call` from `perturb.adapters.mcp`, called directly by the differential script and to confirm the expected class of each new body and URL; `httpx` and `httpx2` to confirm that they refuse an IPvFuture literal and send an internationalized name in ASCII.
- Neither the Python nor the .NET SDK-driven MCP suites ran locally; CI's adapter jobs run them.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 1,144 tests in 3.8 s, 67 more than slice 5a; the MCP suite alone takes 0.6 s.
- Differential check of TypeScript's `endpoint` and `toolCall` against Python's `_endpoint` and `_tool_call`. Earlier seeds differed only on an IPvFuture literal outside ASCII, which httpx refuses, so Python's adapter never sees it. Seeds 11 to 14 gave no difference on 16,000 URLs (about 11,200 with an endpoint) and 16,000 bodies (1,153 tool calls, 183 that could not be written back, 270 batches).
- TypeScript MCP controls, serially, on the MCP suite, about 2 s each. In the first round 38 of 60 were caught, 5 did not compile and 1 did not change the URL it targeted; all were reworded. Fifteen were gaps, described below. In the second round all 59 were caught. The 19 fetch controls were caught again by the fetch suite alone.
- `qualify.py --quick`: passed in 104 s.

**Found while porting.**
- The first draft's endpoint section differed from `urlsplit` in several places, found by reading Python 3.12.16's `urlsplit` and `ipaddress` sources, and its reader flagged every character beyond the BMP as a lone surrogate. Both were fixed before the slice was committed.
- Fifteen controls survived because no test pinned the rule:
  - an IPv4 part above 255, or a last part that fills more bytes than remain: `256.0.0.1` and `1.2.3.256` are names, not `0.0.0.1` and `1.2.4.0`;
  - a full-width colon in the user part, which `urlsplit` refuses under NFKC;
  - a write whose server changes nothing, which records no commit;
  - `DEL`, which Python's compact JSON escapes;
  - the UTF-8 decoder's ranges: overlong forms, encoded surrogates and code points past U+10FFFF are lone surrogates, so the call fails closed;
  - trailing text, a form feed before the value, and a raw control character in a string, each of which makes the body no tool call;
  - an escaped high surrogate before an escape that is no low surrogate.
- The test of a whole read asserted inside the scenario but never read the arm's outcome, so `content-encoding` kept passed it. It now requires the arm to pass.

**Negative controls.**
- Fifty-nine TypeScript controls, 188 in all: a tool's capability and a `call` that stays one; dot segments, escapes and the trailing slash of the path; octal and decimal IPv4 parts and their limits; the dotted tail of an IPv6 address and the `::` that stands for no group; an IPvFuture literal, unbalanced brackets, the NFKC check, text after `]`, the host's case and ASCII form, the default and largest ports; the session id's characters; a probe for every write, fixtures only for reads, the method's case, the lost set, the carried call, the caller's abort, both exposures, a write's commit; a `Request` and a stream body; the bodiless statuses and the dropped headers; the `timeout` and `response_loss` errors; the protocol version and an existing `resultType`; a bigint, a large integer and a float exponent, `DEL`; a batch, a notification, an unwritable call, the depth and digit limits; the decoder's five ranges; trailing text, whitespace, control characters, a raw or escaped surrogate and their pairing; an integer kept exact and a number past the largest double.
- Equivalent and not in the gate:
  - the canonical form of an IPv6 address, which shows only in the key that equality compares and is one to one whichever run of zeros it shortens;
  - the zone and hextet checks that later rules repeat;
  - `session_lost`'s check that the call it marks is the fault's operation. The engine refuses an operation nested in another, even one a timer starts inside the call ("Operation 'audit' was called inside another operation"), so no other operation can meet the carried call.

**Open risks.**
- The A2A wire adapter and the proposal swap are not ported.
- JavaScript has one number type, so a fixture gets a request's `1.0` as the number 1, and an answer that echoes it writes `1` where Python writes `1.0`; .NET's `JsonElement` keeps the text as received. Only an integer beyond 2^53 reaches a fixture as `JSON.rawJSON`. No vector echoes an integral float.
- The SDK's client keeps its session id after a 404 and `terminateSession` throws `StreamableHTTPError` with code 404; the test states it, but a later SDK release that drops the session on 404 would change what the exit test shows, not what the adapter does.

**Commands.**

```powershell
npm run --prefix typescript build
node --test --test-reporter=spec typescript/dist/test/mcp.test.js
python conformance/fitness.py
python conformance/mutations.py --part typescript
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript Agent2Agent wire adapter, over `fetch`, meets every case of `a2a-wire.json` as the other two do, and a mutated wire rule fails the TypeScript suite.
## Slice 5c: the A2A wire adapter

**Decisions.**
- `src/a2a.ts` ports `perturb.adapters.a2a` as the subpath `perturb-agents/a2a`: `INTERVENTIONS` with `task_failed` and `task_failed_after_commit`, and `wireFetch(session, inner, { agents, commits, fixtures, agent })`, the `fetch` an A2A client takes. Fitness declares the layer (`a2a` imports `model` and `engine`), refuses an `a2a` that imports `./mcp.js` or the A2A SDK and a manifest without `@a2a-js/sdk` among the tools, and the API snapshot gained six `a2a.` declarations and changed nothing else.
- The adapters import nothing from each other, so `a2a.ts` repeats the MCP adapter's endpoint, body reading, whole read, compact JSON and JSON reader. The A2A suite ports the MCP suite's tables for them, and the gate runs the MCP controls that apply to the copies (41) on the A2A suite, so neither copy can drift unseen.
- An agent's URL is checked as Python and .NET check it: a host in ASCII without an IPv6 zone, and no space or control character, which .NET's `Uri` would trim or escape. A request's host outside ASCII goes through `domainToASCII`, as httpx sends it.
- Python reads `historyLength: 1.0` as a float and passes the `GetTask` to the agent. JavaScript has one number type, so the reader records, for each object, the properties whose last value was written with a fraction or an exponent.
- The agent's answer is decoded with `TextDecoder`, which strips one byte order mark and replaces bytes that are not UTF-8, as Python's `utf-8-sig` with `replace` does; Node.js's `Response.text()` strips every leading mark.
- The tests drive the A2A JavaScript SDK 1.3.0 (`@a2a-js/sdk`, 2026-09-29), the newest release at least seven days old. It is a development dependency, installed with `--ignore-scripts`; it has no install script and one dependency, `jose` 6.3.1, already in the lock, and its peers are optional. The lock gained only its entry, from the npm registry with sha512 integrity.

**Real SDK paths and fixtures that ran.**
- TypeScript, the A2A JavaScript SDK 1.3.0, in process (no network): its client, `ClientFactory` with `JsonRpcTransportFactory({ fetchImpl: wireFetch(...) })`, against its server, `JsonRpcTransportHandler(new DefaultRequestHandler(card, new InMemoryTaskStore(), executor))`, behind a `fetch` that answers as its Express handler does (a stream as server-sent events, an error before the first event as a JSON-RPC error). The executor runs the refund tool on the message's text. For `task_failed` and `task_failed_after_commit` the client's `sendMessageStream`, `getTask` with and without `historyLength: 0`, `cancelTask` and `resubscribeTask` read the task as failed, with history lengths 1 and 0 and `JsonRpcTaskNotCancelableError` and `JsonRpcUnsupportedOperationError`; a client without the adapter reads the agent's own task as completed, or gets `JsonRpcTaskNotFoundError` after `task_failed`. The agent's own failed task reads the same, with a history of 2.
- TypeScript, the adapter's `fetch` called directly with a scripted inner `fetch`: the 59 cases of `a2a-wire.json`, 18 refused and 3 accepted configurations, 33 endpoint pairs and 24 refused agent URLs, `Request`, stream and `Blob` bodies, a whole read, a write without a change, bodiless answers, replace fixtures, 18 bodies against Python's reading, 37 answers, 16 `historyLength` values, a batch, a notification and the other task methods, and an exploration of a broken and a fixed client.
- Python: `_endpoint`, `_message`, `_task_request`, `_remote` and `_events` from `perturb.adapters.a2a`, called directly by the differential scripts.
- Neither the Python nor the .NET SDK-driven A2A suites ran locally; CI's adapter jobs run them.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 1,229 tests in 3.7 s, 85 more than slice 5b.
- Differential check against Python: the 37 answers and 16 `historyLength` values of the tests, through `_remote` and `_task_request`, gave the same ids and decisions. Seeds 7 and 11, each 4,000 agent URLs (2,110 refused) against `_endpoint` without conversion, about 3,000 ASCII request URLs, and 4,000 bodies against `_message` and `_task_request` (476 messages, 87 task requests, 72 that could not be written back, 113 batches and 537 messages of protocol 0.3 in all), gave no difference.
- TypeScript A2A controls, serially, on the A2A suite, about 2 s each: in the first round 107 of 120 were caught, 8 did not compile under the strict configuration (a symbol left unused) and were reworded, 3 were gaps and 2 equivalent. In the second round all 118 were caught.
- `qualify.py --quick`: passed in 96 s.

**Found while porting.**
- Four of the first draft's tests failed, each on a fact about the platform or the SDK rather than the adapter: a fault applies once unless its `limit` says otherwise; `Response.text()` strips every leading byte order mark; the JavaScript SDK keeps a failed task's status message in its history; and its client raises `JsonRpcUnsupportedOperationError` for a subscription to a task in a terminal state.
- Three controls survived because no test pinned the rule: a batch whose only message is of protocol 0.3 fails closed; a message without an id is a notification and passes unobserved; and only a `GetTask`'s `historyLength` decides whether the adapter answers, so a `CancelTask` or `SubscribeToTask` that states one is answered.
- CI found that the mutation gate could not build the MCP slice's copy (run 52424542348): it left out every folder named `dist`, the MCP SDK's build in `node_modules` among them, and the workstation's runs mutated the package in place. It now leaves out only the package's own `dist`. Forcing the old rule back makes a one-mutant run of `check_typescript` fail with the CI's errors for both SDKs.

**Negative controls.**
- One hundred and eighteen TypeScript controls, 306 in all. The 41 that repeat the MCP controls on the copied helpers; then the agents' checks (none, a space or control character, one named twice, an unregistered operation, a missing probe, the label), the method's case, the conversion of a request's host and its refusal for an agent's, an empty bracketed host, leading spaces and line breaks, the scheme's case, user information, the fragment, an escaped percent sign and a hexadecimal part; the two send methods and three task methods, the misuse check, the rule that an exposure names, a task request about no failed task; a batch, protocol 0.3, a notification, an unwritable message, the message echoed; a task request's id, writability, method and `historyLength` (a float, its bounds, the last value); `about`'s history and its two errors; a replace's context and text, a fixture's object; the failed task's ids, history and made-up id; the event stream's lines, data and fields, a pair of surrogates in an id; the answer's status, byte order mark, media type, error, empty stream, first ids and three parts; the streaming reply, a bigint; the injected errors and statuses, the tasks it keeps, the three exposures, the caller's abort, whether the message was sent, a fixture's message and the offered kinds.
- Equivalent and not in the gate: the refusal of an empty host before its ASCII form, which the check after it repeats, and of an empty id, which every use passes over as it passes over none. As in the MCP adapter, the flight check's operation, the hextet checks that later rules repeat and the canonical form of an IPv6 address have no control; neither has the cap on an IPv4 part's decimal digits, which only spares the conversion, or the check that `historyLength` is an integer, which a number without a fraction or an exponent always is.

**Open risks.**
- The proposal swap of the HTTP adapter (`swap_subject`) is not ported.
- An agent served by the A2A JavaScript SDK answers `GetTask` about its own failed task with two history messages where the adapter answers with one, as the Python SDK's server does. A client that compares the two would see the difference.
- As in the MCP adapter, a fixture gets a message's `1.0` as the number 1 and a replace writes `1`. No vector echoes an integral float.

**Commands.**

```powershell
npm run --prefix typescript build
node --test --test-reporter=spec typescript/dist/test/a2a.test.js
python conformance/fitness.py
python conformance/mutations.py --part typescript
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** The TypeScript HTTP adapter's proposal swap (`swap_subject`) meets every case of `proposal-swap.json` as the other two do; then slice 6's `init`, `compare` and `pool` run in `compare.py`.

## Slice 5d: the proposal swap

**Decisions.**
- `perturb-agents/fetch` gains `ProposalSwap` and `PROPOSAL_INTERVENTIONS` (`swap_subject`, response phase), and `faultFetch` takes `{ proposal }`. With a fixture the adapter reads the request first (a stream is teed), needs a model API, the `model` operation and a boolean or absent `stream`, acts only as the one rule of the one call, refuses any other HTTP fault on the call and offers nothing to exploration. Fitness lets `fetch` import `obligations` for `Fact` and refuses a `fetch` that imports `./semantics.js`. The API snapshot gained `FaultFetchOptions.proposal`, `PROPOSAL_INTERVENTIONS`, `ProposalFixture` and `ProposalSwap` and changed nothing else; the fixture's state is in `#private` fields and `record` and `apply` are `@internal`, so neither enters the snapshot.
- A fixture is read as Python's `_fixture` reads it: numbers keep their text unless they are safe integers, an integer of more than 4,300 digits and a number that is not finite are refused, a separate scanner refuses a member named twice in one object (also when one name is escaped) and nesting deeper than 64, and a string or name with an unpaired surrogate is refused. ES2023 has no `isWellFormed`, so the surrogate test is a regular expression. A byte order mark is refused, because the decoder keeps it.
- Python's `ExperimentStopped` is a `BaseException`, which the adapter's `except Exception` lets through, so the TypeScript adapter rethrows it and turns only other errors into the "Invalid proposal fixture" defect. A failing report of `non-success` releases the body before it rethrows.
- Porting found that Python and .NET disagreed on a JSON answer whose function name is a number or a boolean: Python skipped the function, .NET's `GetValue<string>` threw and the arm ended as Infrastructure Error. A stream already refused it in both. Python now refuses it in a JSON answer too, and `proposal-swap.json` gained `chat-json-name-number` and `responses-json-name-boolean`.

**Real SDK paths and fixtures that ran.**
- TypeScript, the OpenAI Node SDK (the development dependency of slice 5a), in process (no network): `chat.completions.create` and `responses.create`, JSON and streamed, through `faultFetch` over a scripted server, for a broken host that refunds whatever the SDK decoded and a fixed host whose guard refuses the swapped subject; each request passes `{ signal: session.signal }` so the SDK's 10-minute timer does not hold Node.js after an abandoned arm, and the hung server honours the abort.
- TypeScript, the adapter's `fetch` and `rewritten` called directly: the 57 cases and 14 requests of `proposal-swap.json`, the fixture's refusals, string, byte, `Blob`, stream and `Request` bodies, the one-rule guards, a stop, a failing report, a deadline and exploration offers, and 38 requests and answers whose treatment the Python reader settled.
- Python: `ProposalSwap`, `_rewritten` and `_fixture` from `perturb.adapters.transport`, called directly by the differential script, and `integrations/agents/test_adapters.py -k proposal_swap` (71 passed) in the adapters' virtual environment.
- .NET: `TheProposalSwapChangesEachAnswerAsTheConformanceFileSays` in `Perturb.Extensions.AI.Tests` (57 passed), which already refused both new vectors.
- No live model ran.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 1,375 tests in about 4.7 s, 146 more than slice 5c; the fetch suite alone, 210 tests in about 3.4 s.
- Differential check against Python: seeds 1, 2, 3 (6,000 answers and 2,000 requests each) and 7 (3,000 and 1,000), 21,000 answers through `_rewritten` (3,050 that reached the target, 9,098 without one, 8,852 refused) and 7,000 requests through `_fixture` (1,469 accepted). Outputs are compared as the SDKs read them, values in order and numbers by value, because Python writes a float as `repr` does and TypeScript keeps its text. No difference. With the 4,096-character limit and the duplicate-name scanner broken in the build, seed 7 reported 211 differences. On the final code, seeds 7 and 11 (4,000 answers and 1,333 requests each) found none.
- TypeScript swap controls, serially, on the fetch suite, about 4 s each: in the first round 86 of 103 were caught, 12 did not compile and 5 survived; after rewording and six new tests all 103 were caught, and the 19 earlier fetch controls still are. Then the 16 rules set aside as equivalent ran as mutants: 15 survived and one did not compile; three of them were gaps and are now controls, and one was dead code and was removed. A rerun of all 107 then let two survive: the integer check of an index, equivalent after all and dropped, and the reader's number text, which mattered only to a JSON answer once the dead code was gone and is now pinned by a test. All 106 are caught.
- `qualify.py --quick`: passed in 105 s.

**Found while porting.**
- The divergence above, between Python and .NET on a JSON answer's non-string name.
- Six controls survived because no test pinned the rule: a member that is not a string in a stream (a name, a type or arguments), a custom tool call streamed before the target (it must not count as unit 1), a name streamed before any arguments, deltas that a done event contradicts with arguments that are themselves valid, a Responses item that is neither a message nor a call before the target, and arguments that already name the substitute in other spacing, which must reach the SDK as they were.
- Of the 16 rules first set aside as equivalent, three were not: Python refuses a done item at an output index of -1 or 2^31 (and accepts 2^31 - 1), and a delta event without its delta even when no call is swapped, and no test said so. The strict reading's assignment of a stream event's data and type was dead code, since the block already holds the same values, and was removed. With it gone, no test showed that a JSON answer's integer beyond 2^53 and its `1.0` reach the SDK as Python writes them; one now does.
- One existing control's text changed with the request reading (`aborted(input, sent)`).

**Negative controls.**
- One hundred and six TypeScript controls, 412 in all: the fixture's tape, labels, amount bounds and distinct fields and subjects; the four slots of a fact; the arguments' length, key count, subject and amount; the name's type, the target, `before`, both records, the swap, the return and `no-target`; the one rule, the one invocation, `selected` and the refusal to combine; the `faultFetch` type check; the request's branch, `stream`'s default, the API and operation checks, the boolean check, the body kept, the offers and the phase; `non-success`, the body released, the rethrow and the stop; the strict reading of an answer, the apply, the stream's events and the chat and Responses order; the reader's finite check, sign, digit limit, number text, scanner, surrogates and names; the scanner's escapes, whitespace, colon, duplicates, depth and closing; the events after `[DONE]` and the `data:` prefix; the choice count, null calls, the default, the type filters and the invalid call; the required index, an index below 0 or at 2^31 or more, a delta without its delta, and string members; and every rule of `swap`, `swapChunks` and `swapEvents`.
- Equivalent and not in the gate, each run as a mutant that no test can catch: the signal's checks of the flight's API, operation, effect and call, which the request check and the profile's one rule (`invocation` 1, no other filter) already decide; the second validation, which the substitute passes by construction, as labels are short ASCII; a decode that throws its own error, which ends the arm as the same defect; the fixture's message on a defect; the skip of a call whose arguments did not change, whose writes would change nothing; the integer check of an index, which only a safe integer reaches as a number, since the reader keeps the text of any other; missing done arguments, which differ from the joined ones and are refused there; the arrays the scanner opens, whose strings are never followed by a colon; and the spread by code points, since valid arguments are ASCII.

**Open risks.**
- A JSON answer that the swap changed reaches the SDK with its floats written as received, where Python writes them as `repr` does (`1.50` becomes `1.5`). The SDKs read the same values, and no vector pins the text.
- The `perturb.dev/v2` semantic envelope is still not ported; `proposal.v1` runs in `perturb.dev/v3alpha1` definitions.

**Commands.**

```powershell
npm run --prefix typescript build
node --test --test-reporter=spec typescript/dist/test/fetch.test.js
python conformance/fitness.py
python conformance/mutations.py --part typescript
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** Slice 6: the TypeScript command line's `init`, `compare` and `pool` write the same bytes as the other two in `conformance/compare.py`, and the package builds a tarball that installs and runs offline, without publishing.

## Slice 6a: init, compare and pool

**Decisions.**
- `report.ts` ports `reporting.py`'s `pool`, `comparison`, `report_pool` and the comparison in `report`, and `cli.ts` its `init`, `compare` and `pool` commands. Every guard keeps Python's order, so the first refusal of an input names the same problem: the executable design without the seed (with it, for two single runs), one variant, the host's manifest entries outside `perturb.*` with the smallest differing key named, 1 to 100 runs, the bound and the confidence, and the definition's own sampling. The command line checks the sizes, `--confidence` without `--bound` and the bound before it reads any record, as Python's does.
- `pool.json` and `comparison.json` are Python's bytes: `repr` floats through the existing `Float` writer and Python's key order. The paired φ denominator is a `BigInt` product converted once with `Number`, which rounds as Python's int-to-float does. McNemar is the exact tail, a `BigInt`, scaled by 2^(1−n) and rounded once to binary64, half to even, through a correctly rounded `scaled(m, e)` that writes the bits, subnormals included.
- argparse is mirrored where a user can tell: `pool`'s records are the first run of positional values and a later run is "unrecognized arguments"; `--before` takes values up to the next option and may be given once. A `--` joins the run it is in and makes everything after it a value, a later `--` included, and only the first is dropped; left-over arguments are refused by the top-level parser, `perturb: error: unrecognized arguments: -- …`, as argparse refuses them. `init` writes with `wx`, so a second run exits 2; its message is Node's, not Python's errno text.
- The squares of the unpaired Newcombe interval are products in all three SDKs (see below). The contract now says so; its 1e-12 tolerance stays, because .NET's JSON writes some floats in another form and `compare.py` still compares .NET by value.
- The API snapshot gained `Change`, `Comparison`, `Paired`, `Pool`, `PoolOptions`, `comparison`, `pool` and `reportPool`, and `report` an optional `before`; Python's and .NET's surfaces did not change. `mcnemar` is `@internal`.

**Real SDK paths and fixtures that ran.** No protocol boundary changed. Python's `reporting.py` and command line, the .NET `Statistics` and `Reports` and its Release command line, and the TypeScript build, all in process or as local subprocesses; `conformance/sampling.json`'s pools and comparisons; the records of `integrations/agents/results` for the bounds; no live model.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `node --test`: 1,424 tests in about 12 s with two files at a time, 49 more than slice 5d.
- Python and TypeScript command lines on 11 compare and pool cases, files and stdout: byte-identical; `init` writes `experiments/refund.json`'s bytes.
- Differential check against Python, as exact JSON text with refusal messages: seed 1 found one last-digit difference in 300 cases (below). After the fix, seeds 1 and 2 (2,000 cases each) and 3, 4 and 5 (3,000 each) and a sweep of 7,449 McNemar pairs (207 subnormal, 454 zero) found none. With `n / 2` changed to `n / 3` in the build the check reported 24 differences; with the residue at 1,000 it found none until seed 1,007 was added.
- `compare.py`'s `verify_pools`, `verify_bounds` and `verify_tolerance` in three command lines: passed locally (7 s and 56 s).
- TypeScript controls, in place, serially, each on the statistics, command line, targets, profiles and report suites until one fails: 1 to 8 s each.

**Found while porting.**
- The TypeScript `distinct` left out an event's `time`, which Python's dataclass equality and .NET's serialized event compare, so a timed record could count fewer patterns.
- Python's `** 2` and .NET's `Math.Pow` call the Windows C runtime's `pow`, which is not correctly rounded for about 0.055% of the (k, n) squares; the cancellation in `d − sqrt(…)` moved a Newcombe limit by up to 16 units in the last place. The differential check saw it as a difference between Python and TypeScript on Windows. All three now square by multiplying. The cases 1/3 → 8/20 and 3/7 → 4/38 are tests in each SDK; with `** 2` the Python test fails and with `Math.Pow` the .NET test fails, on Windows.
- No test in any SDK pooled seeds that agree modulo 1,000 but not 10,000; seed 1,007 now does in all three.
- A code review of the slice found that `pool a -- b` pooled two records in Python but was refused in TypeScript, which began a new run of positional values at `--`. Python 3.12.16 and 3.14.11 read 15 argument lists with `--` alike; TypeScript now exits as they do on all 15 and prints the same refusals after `error:`. The .NET command line refuses `--` in every command, as before; no document promised it.

**Negative controls.**
- Fifty-four TypeScript controls, 466 in all: the event's time in a pattern; the pool's size, design, variant and host guards; the residue and the chance below 10,000; `stopped_early` from Infrastructure Error, `attrition` and the worst verdict; a confidence without a bound and a bound with declared sampling; the assurance's arm verdict, its verdict for independent sampling, `repeated` and `distinct`; the rounding, the subnormal floor and the exponent of `scaled`; McNemar's tail and cap; pairing the k-th run of a seed; the continuity correction, both attrition rules and the φ sign and denominator of the paired interval; the seeded and pooled design checks, attrition on both sides, the exact-method rule, the unpaired formula and the attrition rule of the comparison; the before record and `comparison.json` a report writes, the run-record refusal and the stale comparison of a pool report, and the pool's assurance; and the command line's `--before` once and its values, the extra records, `compare`'s arity, both size checks, the confidence and bound checks before reading, `init`'s `wx` and folder, the `Before:` line, the exit code and `compare`'s before; and four for `--`: joining the run it is in, dropping only the first, dropping it from the records and naming the top-level parser in a refusal.
- Forty of the first fifty were caught at first and ten survived, each a gap that a test now fills: a pool of a violation and an incomplete run; Infrastructure Error as `stopped_early`; attrition on the before side and under the paired interval; one uniform side, which must not choose the exact method; the before record in a report's page; and the command line's size checks for both sides and its bound check, which were tested only with records that exist.
- Python and .NET controls that restore `** 2` or `Math.Pow` are not in the gate: they are caught on Windows only, and the gate runs on Linux, whose `pow` rounds these squares correctly.

**Open risks.**
- .NET writes some floats in another form, so its `pool.json` and `comparison.json` are compared by value within 1e-12, not by bytes.
- The `semantic` commands and the `perturb.dev/v2` envelope are still not ported.

**Commands.**

```powershell
npm run --prefix typescript build
node --test --test-reporter=spec typescript/dist/test/statistics.test.js typescript/dist/test/cli.test.js
python -m pytest python/tests/test_statistics.py -q
dotnet test dotnet/Perturb.Tests --filter "FullyQualifiedName~StatisticsTests"
python conformance/fitness.py
python conformance/mutations.py --part typescript
.\.venv\Scripts\python scripts\qualify.py --quick
```

**Next acceptance test.** Slice 6b: `npm pack` builds a tarball that installs into an empty project without the network and runs `perturb init`, `run`, `compare` and `pool` there, without publishing.

## Slice 6b: the npm package

**Decisions.**
- The `checks` job packs the package with `npm pack ./typescript --pack-destination dist --ignore-scripts`, after the NuGet packages and from the build the TypeScript gates made, so the tarball is what the tests ran. `files` keeps it to `dist/src`; npm adds `package.json`, the README and the license. The package stays `private`, which makes `npm publish` refuse it.
- `typescript/LICENSE` is a committed copy of the repository's license, as `python/LICENSE` is; the install test compares the packed copy with the root's bytes.
- `conformance/install.py` installs the tarball as a third runtime into an empty project: `npm install --offline --ignore-scripts`, an empty `npm_config_cache` and `npm_config_registry` at `127.0.0.1:9`, where nothing answers. Only a package with no runtime dependency can install that way. The installed `perturb` (`perturb.cmd` on Windows) runs the steps the wheel and the .NET tool run, except `semantic`, which TypeScript has not ported; the four entry points import from the consumer; and `examples/first-agent.ts`, saved as `first-agent.ts` and run by Node.js's type stripping, must print the output that `typescript/README.md` shows.
- `pool --before` joins the steps for all three runtimes: a pool of the broken record, with the fixed one before it, exits 1 with `violation` and a `regressed` comparison.
- `install.py --runtime NAME` (repeatable) tests only those packages and skips the samples that need all three, so the npm part can run on its own.

**Real SDK paths and fixtures that ran.** No protocol boundary changed. npm 10.9.8 and Node.js 22.23.2 packed and installed the tarball on the workstation, with no registry; no SDK other than the package's own code ran in the consumer.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2: the tarball has 40 files, 187.9 kB packed and 691 kB unpacked; `install.py --runtime typescript` from the empty project to the pool took 1.9 s.

**Negative controls.** Each was applied to the package, packed again and run with `install.py --runtime typescript`, then restored, after which the run passed:
- a runtime dependency (`left-pad`) in `package.json`: the install failed with `ENOTCACHED`, since the registry answered nothing;
- one byte added to `typescript/LICENSE`: "typescript/LICENSE drifted";
- one refund count changed in the README's printed output: "typescript/README.md shows other output".

**Open risks.**
- The full `install.py`, with the wheel, the .NET tool and the samples, runs only in the CI's `checks` job; the workstation ran the npm part.
- Running the example as `.ts` needs Node.js 22.18 or later; the CI's `'22'` resolves to the newest 22.x.
- Publishing waits for the owner to reserve `perturb-agents` and set up provenance.

**Commands.**

```powershell
npm run --prefix typescript build
npm pack ./typescript --pack-destination dist --ignore-scripts
python conformance/install.py --runtime typescript
```

**Next acceptance test.** The `semantic` commands and the `perturb.dev/v2` envelope in TypeScript: `conformance/compare.py` runs its semantic checks in three command lines with Python's bytes from TypeScript, and `install.py` stops skipping `semantic` for the npm package.
## Slice 7: the semantic envelope

**Decisions.**
- `src/envelope.ts` ports Python's `semantics.py` envelope and `semantic_search.py` rule for rule: `SemanticPlan`, `SemanticRun`, `runSemantic`, `SemanticSearch` and `exploreSemantic`, and the `semantic run`, `explore`, `verify` and `verify-search` commands ([ADR 0038](../adr/0038-typescript-engine.md#slice-7-the-semantic-envelope)). Validation runs in Python's order, so the first refusal is Python's message.
- The tape anchors each fact after the events recorded so far, through an internal `Session.recorded()`, and latches the arm as an Infrastructure Error when a fact is refused, even if the agent catches the error. It catches every error where Python catches `ValueError`, because a TypeScript validator can only throw `ValidationError` or a defect, and either one must end the arm.
- The search reader budgets each run by the compact ASCII JSON Python writes it as and reads the decoded value directly. TypeScript's strict decoder refuses `Infinity`, which Python's `json.loads` accepts; reading the value avoids a second decode without changing what is accepted.
- `pythonJson` writes a decoded float as Python's `json.dumps` writes it: `1.5`, `100000.0`, `-0.0`, `Infinity`. No record a writer makes holds a float; a forged one is refused with "Semantic derivation differs from evidence", as in Python.
- `compare.py`'s semantic check runs in three command lines: every record is verified by both other readers, all three records must be equal, every rejection exits 2 in each, and each finding is reproduced by another runtime (Python's by .NET, .NET's by TypeScript, TypeScript's by Python).

**Real SDK paths and fixtures that ran.** No protocol boundary changed. The envelope ran with its built-in variants; the shared vectors `semantic-refund.json`, `semantic-policy.json`, `semantic-authority.json` and `semantic-rejections.json` ran in the TypeScript suite, and `conformance/compare.py` ran the three command lines.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2: the TypeScript suite has 1,445 tests (19 in the envelope suite, about 2.4 s alone); `compare.py`'s semantic check over three command lines took 124 s; `install.py --runtime typescript` took 2.1 s.

**Findings.**
- Seven `run` and `explore` cases printed the same lines, exited with the same codes and wrote the same bytes in Python and TypeScript, and the fourteen cross-verifications agreed before `compare.py` was changed.
- The .NET mutation gate's hand-counted oracle tests were stale: commit `f095536` added two theory rows to the Newcombe test, and every .NET shard of CI run 52448421594 failed its baseline with `(878, 876)`. The count now includes them.
- The TypeScript mutation worker copied the report templates without `semantic.html`; it now copies it.

**Negative controls.** Fifty-one TypeScript controls (466 to 516) remove or invert one rule each, in the envelope, the tape, the readers' budgets, the search's evidence rules, `Session.recorded`, the float text, the report's obsolete files and escaping, and the command's action, limits, budget and printed lines. Forty-seven were caught at first. Two did not compile under the strict configuration, an unread member and a dangling operator, and were reworded; both are caught. Two survived: `verify` and `verify-search` read past the limit of a design and of a record, and the tests padded a document with whitespace after it, so a shorter read still parsed. The tests now pad before the document, which Python reads whole too (exit 1 for both), and both controls are caught.

**Open risks.**
- TypeScript's decoder refuses `NaN`, `Infinity` and integers beyond 2^53 − 1, which Python reads; no writer makes them, and the reader refuses such a record either way, with another message.
- The three-way semantic comparison takes about 2 minutes; it runs in the CI's `compare` job, not in `--quick`.
- Publishing waits for the owner to reserve `perturb-agents` and set up provenance.

**Commands.**

```powershell
npm run --prefix typescript build
node --test --test-reporter=dot typescript/dist/test/envelope.test.js typescript/dist/test/cli.test.js
python -c "import sys; sys.path.insert(0, 'conformance'); import compare; compare.verify_semantic_profiles()"
python conformance/install.py --runtime typescript
python conformance/mutations.py --part typescript
```

**Next acceptance test.** A Node.js agent host in `integrations/agents` that runs the reference experiments through `perturb-agents/fetch` against the scripted model: the broken variant fails, the fixed one passes, and its records equal the Python and .NET hosts'.

## Slice 8: the scripted model (#89, slice 2)

**Decisions.**
- `src/scripted.ts` ports the Python and C# `ScriptedModel` as a `fetch` ([ADR 0084](../adr/0084-typescript-scripted-model.md)), exported as the subpath `perturb-agents/scripted`. It imports nothing, neither an SDK nor the engine, and `conformance/fitness.py` now enforces that.
- No vectors held the Python and C# models to each other. `conformance/scripted-model.json` holds six cases written once from Python's model, and the three suites read every case. Call arguments are compared as JSON values: Python writes `json.dumps` spacing, while C# and TypeScript write compact JSON, and an SDK parses both alike.
- A refused step throws the runtime's usual error: `TypeError` in Python and TypeScript, `InvalidOperationException` in C#. TypeScript also refuses a non-function script, a body that is not a JSON object and an aborted signal.
- The model does not stream, as in Python and C#. The recorded model of pull request #108 follows once that lands.

**Real SDK paths and fixtures that ran.** The TypeScript suite drives the model with the OpenAI SDK for Node.js (Chat Completions, and Responses with `previous_response_id`), with `OpenAIChatCompletionsModel` and `OpenAIResponsesModel` of the OpenAI Agents SDK through a tool loop, and under `faultFetch` with `rate_limit`. C# posts the vectors through `HttpClient` and Python through an `httpx2` request. No live model ran.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- `scripted.test.ts` has 16 tests;
- C# `ScriptedModelTests` pass 6 of 6;
- Python `test_adapters.py -k scripted_model` passes 7.

**Findings.** The three runtimes answered all six cases alike; no behaviour had to change.

**Negative controls.**
- Changing one call id in the vectors fails exactly that case in C#.
- Eight TypeScript mutation controls, each caught by `scripted.test.js`, break one rule each: call id numbering, `tool_choice: "none"`, the stored conversation, the JSON-string result, the empty call list, the 404 status, the aborted signal and the Responses tool filter. One did not compile at first, because an unread `parsed` lost its narrowing. It was reworded and is caught.
- `fitness.py` refuses `scripted` importing `openai` or the engine, and `index` importing `scripted`.

**Open risks.** A behaviour that no case covers can still differ between the runtimes. New cases should come from a behaviour that a host relies on.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript/dist/test/scripted.test.js
dotnet test dotnet/Perturb.Tests -c Release --filter "FullyQualifiedName~ScriptedModelTests"
python -m pytest -q integrations/agents/test_adapters.py -k scripted_model
```

**Next acceptance test.** A Node.js agent host in `integrations/agents` that runs the reference experiments through `perturb-agents/fetch` against this scripted model: the broken variant fails, the fixed one passes, and its records equal the Python and .NET hosts'.

## Slice 9: a Node.js agent host (#89, slice 3)

**Decision** ([ADR 0085](../adr/0085-a-nodejs-agent-host.md)).
- `typescript/hosts/refund_openai_agents.ts` runs the reference refund agent on the OpenAI Agents SDK for JavaScript, with `instrumentTools`, `faultFetch` and the scripted model. It is the twin of the Python OpenAI Agents host: the same experiment files, prompts, tools, model rule, retries and flags.
- The package build compiles it to `dist/hosts`, which the package does not ship. `conformance/adapters.py` runs it as `openai-agents/typescript` on both APIs, and the `adapter-hosts` shards set up Node.js and build the engine first.
- The host treats a `TypeError` from the run as a failed request, beside `APIError` and `AgentsError`. The Node.js SDK does not retry a body cut while it reads it whole, so the cut reaches the agent as `fetch`'s `TypeError`.

**Real SDK paths and fixtures that ran.** `@openai/agents` 0.25.0 with `OpenAIChatCompletionsModel` and `OpenAIResponsesModel` over `openai` 7.80.0, through `faultFetch` and the scripted model. The experiment files in `integrations/agents` ran on both APIs: the five reference experiments, the stop run, the malformed call, the filtered reply and the depth-1 exploration of `safety.json`. The Python references ran beside them: Agent Framework (`.venv-agents`), the A2A host and the OpenAI Agents host (`.venv-oa`). No live model ran.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- The records of every reference experiment and of the stop run equal the Agent Framework host's.
- The malformed call is `refused`. The broken filtered reply is `raised` with the Python OpenAI Agents host's record on both APIs.
- The caught errors are `ModelRefusalError` (Chat Completions), `ModelBehaviorError` (Responses) and `BadRequestError` (filtered prompt), as in Python.
- The explorations try the reference's 47 faults, with verdicts only `passed` and `violation`.
- 61 files of the runs hold no private text.

**Findings.**
- The first host caught only `APIError` and `AgentsError`. A `cut` on any model call then ended its treatment as Infrastructure Error, and every exploration was incomplete. Catching `TypeError` fixed it.
- On the broken host a `cut` on model #3, after the refund, is a finding that no Python host has: the host runs the agent again and refunds twice. `unsafe()` adds it for the TypeScript host.

**Negative controls.**
- The host without the `TypeError` catch: the safety explorations are incomplete, and `checked()` refuses verdicts other than `passed` and `violation`.
- `unsafe()` without the TypeScript addition: the broken explorations differ from the expected findings by exactly `('cut', 'model', 3)` on both APIs.
- `scripts/workflows.py` refuses the setup-node condition without the `adapter-hosts` jobs.

**Open risks.** Only the OpenAI Agents SDK runs on Node.js, without streaming and without MCP or A2A tools. The host catches every `TypeError`, so a defect of its own that throws one would read as a provider error. The control arm would then hand off, and the records would no longer equal the reference.

**Commands.**

```powershell
npm run --prefix typescript build
node typescript\dist\hosts\refund_openai_agents.js integrations\agents\safety.json --variant broken --api chat --explore --depth 1 --out out\js-safety
python scripts\workflows.py
python conformance\fitness.py
```

**Next acceptance test.** The harness API in TypeScript: `attach` an existing agent and run a definition against it, with the records of the Python harness for the same definition.

## Slice 10: the attach harness, its host and reference application A (#89, slices 4 and 5)

**Decision** ([ADR 0087](../adr/0087-typescript-attach-harness.md)).
- `perturb-agents` exports `attach`, a port of Python's `perturb.harness` checked against C#'s `Harness`, with parallel and resumed searches ([ADR 0074](../adr/0074-parallel-and-resumed-searches.md)). `wireModel` and `wireTools` are in the `fetch` and `tools` subpaths, and `runHost` is in the new subpath `host`.
- JavaScript shows no call of a function that the host forgot to wire, so `wireModel` refuses the model request that offers an unregistered tool, before it is sent.
- The third copy of reference application A is a tool loop on the official OpenAI SDK, because the OpenAI Agents SDK refuses a garbled call before tool code runs and its records could not equal the other two.

**Real SDK paths and fixtures that ran.** `openai` 7.80.0, Chat Completions, through `wireModel` and the scripted model, in reference application A. `wireTools` also ran on a tool built by `@openai/agents` 0.25.0, which it refuses. The shared fixtures are `host.json`, `rule-ids.json` and `reference/support/expected`. The Python and C# copies ran beside it on Agent Framework. No live model ran, and no Node.js agent framework was attached.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- The three languages write the same 35 files for the three searches of application A, apart from the manifest and Python's `gather` flag, and the three command lines verify and compare them alike.
- Fifteen commands of the Python and the TypeScript host gave the same exit codes, 210 lines and 54 files, apart from the manifest.
- The harness suite has 128 tests, the host suite 50 and the application 14.

**Findings.**
- Mutation controls that survived at first showed five rules without a test, one assertion that could not fail because it ran inside an arm, and one flag that could not matter. The [status](../development-status.md#the-typescript-harness-and-reference-application-a-89-slices-4-and-5) lists them.
- The shared rule ids had no case at their limit of 48 characters. They have two now.

**Negative controls.**
- `change_plan` left unwired in application A: the control arm ends as Infrastructure Error before the first tool call, and no plan changes.
- `wireModel` with its refusal disabled fails six tests of `fetch.test.js`.
- One changed check id in a JUnit file or a record of application A fails `alike` in `conformance/adapters.py`.
- `conformance/fitness.py` refuses the harness importing an adapter or the host, the host importing an adapter, and the package root importing the host.

**Open risks.**
- A raw function under the name of a registered tool is not detected, nor is an agent that reaches its model by another way than `fetch`.
- The TypeScript mutation jobs run 161 more controls. The new ones build the package and run one suite, but the job time needs watching.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript\dist\test\harness.test.js
node --test typescript\dist\test\host.test.js
npm ci --prefix reference\support\typescript --ignore-scripts
node --test reference\support\typescript\test\support.test.ts
python conformance\fitness.py
```

**Next acceptance test.** A live run of the Node.js host on a recorded deployment, with its table row beside the Python and .NET hosts.

## Slice 11: the scaffold of `perturb init --agent` (#89)

**Decision** ([ADR 0057, amendment](../adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89)).
- The TypeScript command line writes a toy agent and its host as two `.mts` files that Node.js 22.18 or later runs without a build. An `.mts` file is an ES module whatever the folder's `package.json` says.
- It offers `plain`, `openai` and `openai-agents`: the agents whose model and tools the harness wires on a real SDK in the tests. The Vercel AI SDK and LangChain are tested for tools only.
- A wrapped tool method is as enumerable as the original, and an instrumented definition is known by its method ([ADR 0077](../adr/0077-typescript-tools.md)).

**Real SDK paths and fixtures that ran.** `openai` 7.80.0 and `@openai/agents` 0.25.0, both on Chat Completions through `wireModel` and the scripted model. Each ran in the package's own build and from the packed tarball in an empty project with the two SDKs linked in. The shared fixtures are the cases of `init` in `arguments.json`. No live model ran, and the Responses API was not used.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- The plain host printed the same bytes as Python's for `capabilities`, `explore`, `accept`, `gate`, the broken gate and `reproduce`.
- The three main variants passed `accept` and `gate`. The broken ones failed the gate with one new finding (`plain`) and two (on a model).
- The new suite takes 9 seconds. It also passes on Node.js 24.22.1 and 26.15.1.

**Findings.**
- A tool built from a spread of its wired definition had no function. The capability report still called it wired, because discovery hands out the definitions themselves. The engine reported such a run as `Not Exercised`, not as a pass.

**Negative controls.**
- With the wrapper not enumerable, or with a second wiring let through, two tests of `tools.test.js` fail.
- With the refusal to overwrite disabled, or `--agent` ignored, three tests of `arguments.test.js` fail.
- A main variant that retries blindly, or whose refund is not idempotent, fails its test of `scaffold.test.js`.

**Open risks.**
- The scaffold's agents follow the two SDKs' current types. A new major version can break the strict type check before it breaks a run.
- `install.py` links the SDKs from the repository. It does not show that npm can install them beside the package.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript\dist\test\scaffold.test.js
node --test typescript\dist\test\arguments.test.js
node --test typescript\dist\test\tools.test.js
python conformance\install.py --runtime python --runtime typescript
```

**Next acceptance test.** A live run of the Node.js host on a recorded deployment, with its table row beside the Python and .NET hosts.

## Slice 12: an answer's tool calls as one gather (#89)

**Decision** ([ADR 0067, amendment](../adr/0067-parallel-tool-calls.md#amendment-the-typescript-harness-89)).
- `wireModel` reads which calls each answer asks for, as the agent reads the body. `wireTools` runs the ones that start together through `port.member`.
- A call is found by the id its framework passes to the tool. Without an id, it is found by its tool and its input, in the latest answer that asks for them. Under an unknown id, it runs alone.
- `capabilities()` says that reordering is supported only when both seams are wired.

**Real SDK paths and fixtures that ran.** `@openai/agents` 0.25.0 over `openai` 7.80.0 ran the whole case on Chat Completions and Responses, in JSON and as a stream, offline on the scripted model. The ids also ran through `ai` 7.1.23 (`tool`) and `@langchain/core` 1.5.7 (a `DynamicStructuredTool` invoked with a tool call), each called by the test in place of its framework's own loop. No live model ran.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2:
- On the Agents SDK, each of the four searches tried 40 candidates, three with `defer`, and found `defer on release #1`.
- The sequential loop's search tried 37 candidates and no `defer`.
- Application A's 35 files are the same bytes before and after.

**Findings.**
- Four tests of the seam failed before the change, when they should have passed: the fixture's goal failed their control, so no treatment ran. They assert on what the agent saw, after the run.
- The first version searched the whole text of a stream at each chunk. It now reads each event once.

**Negative controls.**
- A loop that runs the calls one after another records no `gather` and is offered no `defer`.
- With an id that no answer holds, equal arguments do not place the call.
- A seam that waits for the end of the body to place the calls of a stream fails six tests of `fetch.test.js`.
- A seam that reads ahead of its agent, drops its cancellation, or hands on a changed `url` fails a test of `fetch.test.js`.

**Open risks.**
- A framework that changes a tool's input and passes no id leaves its calls ungrouped, while `capabilities()` still says "supported when the framework runs an answer's tool calls at once".
- A framework that starts a call before the answer is complete runs it as an ordinary one.
- Python's adapters for the OpenAI Agents SDK and LangGraph still do not group calls.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript\dist\test\grouped.test.js
node --test typescript\dist\test\tools.test.js
node --test typescript\dist\test\harness.test.js
node --test typescript\dist\test\fetch.test.js
```

**Next acceptance test.** A live run of the Node.js host on a recorded deployment, with its table row beside the Python and .NET hosts.

## Slice 13: tools an SDK built, and unwired functions (#89)

**Decisions** ([ADR 0077, amendment](../adr/0077-typescript-tools.md#amendment-tools-that-an-sdk-built-89), [ADR 0087, amendment](../adr/0087-typescript-attach-harness.md#amendment-a-function-that-the-harness-did-not-wire-89)).
- A constructed tool is wired when its host's own methods are its seam: a local shell and an `apply_patch` editor. Any other kind is refused with what to do instead.
- A request may offer the model only tools that the harness knows, built-in ones and those that the conversation adds included. A type that Perturb does not know is refused until the host states it.
- An agent that runs the definitions `wireTools` was given ends its arm at the first tool call. A write through another copy ends it when its record changes unexplained.

**Real SDK paths and fixtures that ran.** `@openai/agents` 0.25.0 over `openai` 7.80.0, offline: its runner with a shell and an editor on the Responses API, and an agent used as a tool on Chat Completions. Each kind of tool was built by the SDK's own constructor. `@langchain/core` 1.5.7 ran a `DynamicStructuredTool` that the agent kept. The request checks read hand-written bodies, in the shapes of `openai` 7.80.0's types. No live model ran, and no computer or container was driven.

**Measured.** On the i7-12700K workstation, Node.js 22.23.2: application A's 35 files are the same bytes before and after.

**Findings.**
- `wireModel` let a local shell, an editor and a computer pass. The reports listed the wired tools only, so nothing showed that the others ran unseen.
- The brief for this slice assumed that Python and C# detect a raw function under a wired tool's name. They do not, so there were no messages to port.

**Negative controls.**
- A wired tool that uses another's function within its own call passes.
- A call that a framework refused passes, also while a recorded write moves the same record.
- Hosted tools, a shell in a container and server-run searches pass.
- With the refusal raised but not latched, an SDK that turns errors into text hides it, and two tests fail.

**Open risks.**
- A read or an opaque call through another copy of its function leaves no trace.
- The list of tools that the provider runs follows `openai` 7.80.0. A new hosted type is refused until it is stated or added.
- The guard replaces the function in the host's own definition while an arm runs. Code of the host that calls it outside an arm at that moment would be refused too.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript\dist\test\tools.test.js
node --test typescript\dist\test\harness.test.js
node --test typescript\dist\test\fetch.test.js
```

**Next acceptance test.** A host and a scaffold on the Vercel AI SDK, whose records equal the other hosts'.

## Slice 14: the Vercel AI SDK (#89)

**Decisions** ([ADR 0057, amendment](../adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89), [ADR 0085, amendment](../adr/0085-a-nodejs-agent-host.md#amendment-the-vercel-ai-sdk-host-89), [ADR 0038, slice 5a](../adr/0038-typescript-engine.md#slice-5a-model-faults-over-fetch)).
- `init --agent ai-sdk` writes a toy agent, and `refund_ai_sdk.ts` runs the reference agent. Both use the SDK's own loop and its OpenAI provider.
- The two Node.js hosts share one workload, `refund.ts`.
- A lost connection in `cut` and `response_loss` carries the cause that `fetch` gives it.
- A tool that the provider runs is refused in `wireTools` with what to do instead.

**Real SDK paths and fixtures that ran.** `ai` 7.1.23 with `@ai-sdk/openai` 4.0.145, offline over the scripted model: `generateText` in the host, the scaffold and the exit test of grouped calls, and `streamText` in that test, on Chat Completions and Responses. Local servers that closed their connection, and one that never answered, gave the real errors. No live model ran.

**Measured.** On the i7-12700K workstation: 38 runs of each Node.js host; the whole matrix of 714 is CI's. The OpenAI Agents host's 38 records are the same as before the split. The comparison with the Python and .NET hosts is the gate's: locally the AI SDK's records were compared with the OpenAI Agents host's.

**Findings.**
- Perturb's `cut` made the SDK give up where it retries in production. The finding it caused was false.
- The SDK does not retry a request that timed out, whoever set the deadline. An agent on it that retries failed requests itself can repeat a write.

**Negative controls.**
- With `toolCallConcurrency: 1`, the SDK runs an answer's calls one by one, and none of them is grouped.
- Without the cause, or with another code in it, the SDK sends a cut request once, and the tests fail.
- The fixed host passes all 47 single faults on both APIs.

**Open risks.**
- The cause that Perturb gives names undici's error. A client that reads more of it, such as its `socket`, sees less than in production.
- The SDK's own back-off, two seconds and more, applies to a cut request, because no header of the answer shortens it.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript\dist\test\fetch.test.js
node typescript\dist\hosts\refund_ai_sdk.js integrations\agents\safety.json --variant broken --api chat --explore --depth 1 --out out\ai-safety
```

**Next acceptance test.** A live run of a Node.js host on a recorded deployment, with its table row beside the Python and .NET hosts.

## Slice 15: LangGraph.js (#89)

**Decisions** ([ADR 0057, amendment](../adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89), [ADR 0085, amendment](../adr/0085-a-nodejs-agent-host.md#amendment-the-langgraphjs-host-89), [ADR 0038, slice 5a](../adr/0038-typescript-engine.md#slice-5a-model-faults-over-fetch)).
- `init --agent langgraph` and `refund_langgraph.ts` mirror Python's LangGraph scaffold and host: a `StateGraph`, a `ToolNode` and LangChain's OpenAI chat model.
- A lost connection in `cut` and `response_loss` is `fetch`'s own error, words included. Its cause says what Perturb did.
- LangSmith tracing is off in both, by deleting its four variables from the process's environment.

**Real SDK paths and fixtures that ran.** `@langchain/langgraph` 1.8.2 and `@langchain/openai` 1.9.1 over `@langchain/core` 1.5.7 and `openai` 7.80.0, offline over the scripted model, on Chat Completions and Responses: the host, the scaffold, and the exit test of grouped calls, streamed or not. Python's `langgraph` 1.3.4 and `langchain-openai` 1.8.11 ran beside it from their hash-locked environment. Local servers that closed their connection, never answered, or stood in for LangSmith gave the real behavior. No live model ran.

**Measured.** On the i7-12700K workstation: 38 runs of each LangGraph host, equal in all. The whole matrix of 752 is CI's.

**Findings.**
- With Perturb's words in the error of a `cut`, the exploration of LangGraph.js reports `cut` on model #3, which LangChain retries in production.
- The host first took none of LangChain's errors for a failed request: `instanceof` compared them with the ES module copy of `openai`, and LangChain throws those of the CommonJS copy.
- With `jsonSchema`, the Vercel AI SDK runs a tool on arguments of the wrong type unless it is given `validate`. LangChain checks the schema and tells the model.

**Negative controls.**
- With the words, the code or the cause changed, a suite that compares the error with a real one fails.
- Without the deletion of the variables, the scaffold and the host each reach the local LangSmith endpoint.
- The broken scaffold is gated out with two findings, and the fixed host passes all 47 single faults on both APIs.

**Open risks.**
- LangChain's list of `fetch`'s messages is its own copy. A Node.js release that changes a message would end LangChain's retries in production too, and the comparison with a real server would show it.
- The waits of LangChain make `model-outage` slow. They sleep, in a pool of their own.
- LangGraph.js 1.x has other ways to build an agent, such as `createReactAgent`. They use the same `ToolNode` and chat model but were not run.

**Commands.**

```powershell
npm run --prefix typescript build
node --test typescript\dist\test\scaffold.test.js
node --test typescript\dist\test\grouped.test.js
node typescript\dist\hosts\refund_langgraph.js integrations\agents\safety.json --variant broken --api responses --explore --depth 1 --out out\lg-safety
```

**Next acceptance test.** A live run of a Node.js host on a recorded deployment, with its table row beside the Python and .NET hosts.
