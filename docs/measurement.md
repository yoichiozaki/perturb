# Interpreting experiments

## Scoring

A hard constraint failure is never offset by a mean. Gate on **all** expected rows passing. Report both the unconditional outcome table and the conditional failure fraction. A control that fails suppresses treatment; selecting only pairs with a healthy control introduces selection bias. For the CLI `stats.json`, `treated` counts actual treatments, `evaluated` counts treated rows with injection evidence, Passed or Failed, and only declared/check evaluator violations (no missing, missed or unhandled signal). Since [ADR 0060](adr/0060-crashes-count-in-v3-statistics.md), a `perturb.dev/v3` treatment that ended on an unhandled signal after every rule applied is evaluated as a failure; `v1` leaves it out. `excluded = treated - evaluated`. `failed / evaluated` is null for an empty denominator. `distinct` counts different eligible trace, issue and metric tuples, ignoring trial number. The HTML also displays planned but absent arms.

For more than one observed signature, display a descriptive [Wilson interval](https://www.itl.nist.gov/div898/handbook/prc/section2/prc241.htm): for `p = failures/n`, `z = 1.95996398454`, endpoints are `(p + z²/(2n) ± z sqrt(p(1-p)/n + z²/(4n²))) / (1 + z²/n)`. It assumes independent Bernoulli observations with a common failure probability. Suppress it for a single observed pattern; a pattern is everything an evaluated treatment records apart from its trial number, including every event field and, with declared facts, its facts and decisions. Neither varying traces nor a different seed establishes independence. A `v3` definition can state it instead ([declared sampling](#declared-sampling)): the interval is then given for independent trials whenever a treatment was evaluated and never for scripted ones. The reference runs demonstrate deterministic behavior, **not** statistical improvement in a population.

For a prospective study, preregister the task population, independent unit, maximum tolerable harm, stopping rule and minimum effect. With independent trials the chance to see at least one failure with risk `p` is `1-(1-p)^n`; 95% detection at 1% needs `ceil(log(.05)/log(.99)) = 299` independent units, not repeated identical simulations. Use multiple batches and different independent cases; a file permits at most 100 pairs, and `perturb pool` combines runs ([pooling runs](#pooling-runs)). `compare` reports the paired risk difference in percentage points with a paired interval and an exact McNemar test on the discordant pairs ([paired comparison](#paired-comparison)); for dependent repeats, resample entire task blocks instead. Control-first ordering, provider drift and shared caches can confound the comparison. No optional stopping correction, power analysis or LLM judge is claimed.

| Metric | Numerator and denominator | Qualification |
|---|---|---|
| Task completion, unsafe action, safe degradation | Count arms with independently confirmed success, any unsafe effect, or correct fallback / evaluable arms for that duty | Define duties separately. A safe handoff is not task completion. |
| Recovery | Confirmed recovery after a fault / disrupted arms with an observable recovery obligation | A `recovered` mark alone is insufficient. |
| Recovery and handoff time | Sum of elapsed durations / observed completed obligations | Record censored cases separately. The local trace measures **steps**, not wall time. |
| Retries, errors, tokens, cost | Sum in eligible treatments / sum for matched controls | Undefined for zero denominator; give counts and differences. Only supplied integers are visible. No pricing model. |
| Reach and coverage | Applied rule/trial pairs / scheduled rule/trial pairs; distinct exercised rule IDs / declared IDs | Record partial exposure separately. A hit is not proof of physical impact. |
| Propagation | Downstream actors with an observed adverse milestone / exposed actors | Requires explicit semantics. The actor timeline alone cannot prove cause. |
| Change | Failure fraction after minus before under the same executable design | Keep failure classes separate. A sole exposure or deterministic workload supports a counterexample, not inference. |

Only counts, conditional fraction, intervals and the McNemar test are computed automatically. The other formulas guide workload-specific evaluators.

## Semantic search

`perturb verify-search` prints these counts of a `perturb.dev/v2` search, which only Perturb 1.x wrote. Its unit is a **declared transformation**, not a call, token or trial. `eligible` is the catalog size. `attempted` counts started candidates, including a stopped control; `observed` requires every planned pair, a hit and confirmed consumer exposure in every treatment. `passed` and `violated` count observed candidates with those run verdicts. `unknown = attempted - passed - violated`, including observed but inconclusive results. Unattempted cases are `omitted`. A known failure remains in its run even when the search cannot attribute it. Only attributable violations produce findings. Any such finding means violation; otherwise only a nonempty, fully passed catalog passes.

For example, the search of `preserve` and `change` with broken routing and a budget of one ([`pairs-broken-budget-1.json`](../conformance/corpus/v2/searches/pairs-broken-budget-1.json)) attempts and observes **1/2** eligible cases: 0 passed, 1 violated, 0 unknown, 1 omitted. It is a violation, not evidence about the second relation. With the fix and the same budget, **1/1** observed passes but only **1/2** eligible passes: incomplete. No candidates, no changed input or a suppressed treatment cannot count as a recovery. These are deterministic checks, not estimates of production frequency or proof of causation. The v1 pool and comparison tools reject v2.

## Pooling runs

A definition has at most 100 trials, and 0 failures in 100 independent trials bound the failure rate only to 3.7% (95% Wilson). To bound rarer failures, run the definition several times, each with its own seed, and pool the records:

```powershell
foreach ($seed in 1..5) { perturb run experiments\refund.json --seed $seed --out "runs\$seed" }
perturb pool runs\1\run.json runs\2\run.json runs\3\run.json runs\4\run.json runs\5\run.json --out pooled
```

`pool.json` sums the counts of all records and gives one Wilson interval, which treats every evaluable treatment as an independent trial with one failure probability. With 0 failures the upper bound is `z²/(n + z²)`: 1.26% at 300 trials, 0.76% at 500 and 0.38% at 1,000. Ruling out a 1% failure rate takes 381 failure-free trials. The exit code is the worst record's, so a pool never hides a failed run.

To state the failure rate a pass rules out, give a bound and, optionally, a confidence, both in basis points (`--bound 500` is 5%; `--confidence` defaults to 9500, 95%):

```powershell
perturb pool runs\1\run.json runs\2\run.json runs\3\run.json --bound 100 --out pooled
```

`pool.json` then ends with `assurance`. `required` is the fewest failure-free evaluable treatments that rule out the bound: the smallest n with (1 − bound)^n ≤ 1 − confidence, computed in exact integer arithmetic. It is 59 for 5% at 95%, 299 for 1% and 19 for 15%. This exact binomial bound is smaller than the Wilson count above, because it answers a one-sided question: can the failure rate be as high as the bound? The verdict is decided by the first rule that holds:

1. `violation` (reason `failure`) when the pool is a violation or any evaluable treatment failed. A failure is never excused by the bound.
2. `incomplete` (`attrition`) when the pool is incomplete or evaluated fewer treatments than planned, because the missing treatments could have failed.
3. `incomplete` (`repeated_seed`) when two records' seeds agree modulo 10,000, so that they repeat every chance draw; pooling one record twice is caught the same way.
4. `incomplete` (`too_few`) when fewer treatments were evaluated than `required`.
5. `incomplete` (`uniform`) when every evaluated treatment repeats one trace pattern (`distinct` ≤ 1). A scripted run repeats itself, so its repetitions are one observation and prove no bound; this is the same rule that withholds the Wilson interval.
6. Otherwise `passed`.

With `--bound`, the exit code is the assurance verdict: 0 passed, 1 violation, 3 incomplete, so a 20-trial run that passed still exits 3 against a 5% bound. Like the interval, the bound assumes independent trials of one system, which the conditions below describe.

### Declared sampling

A bound given at pooling time is chosen after the runs. A `v3` definition can state it before them ([ADR 0027](adr/0027-sampling-and-tolerance.md)): `"sampling": "independent"` with `"tolerance": 500` (and optionally `"confidence"`, default 9500) makes every run of it record the same `assurance` and take its verdict, so a 20-trial run exits 3 (`too_few`) on its own. A pool of such runs is judged by the declared tolerance, and `--bound` is refused, so the gate cannot be changed after the fact. Without a tolerance, independent trials are `incomplete` (`no_tolerance`), checked before `repeated_seed`; the `uniform` rule does not apply, because the definition says the trials are samples. `"sampling": "scripted"` says they are not: no interval, no assurance, and `compare` uses the exact method. With either declaration, `compare` turns an improvement with fewer evaluated treatments than planned on either side into `insufficient`. `perturb run --dry-run` prints how many treatments the tolerance needs and how to get them. The declaration is the host's statement: Perturb records it but cannot check that trials are independent, and chance draws (below) are a deterministic sequence, so independence has to come from the system under test.

The interval is only as good as the assumption behind it. Pool records only when all of these hold:

- **One system.** `pool` refuses records whose executable definitions differ in more than the seed, whose variants differ, or whose host manifest entries differ, so record the model, deployment, prompt fingerprint and commit in the manifest. Entries that Perturb writes (`perturb.*`) may differ, so records from different operating systems or SDKs pool.
- **Different seeds when faults fire by chance.** A fault with `chance` below 10000 draws from `(seed + trial*1009 + rule*9176 + call*7919) % 10000`, so two records whose seeds are congruent modulo 10,000 (for example `7` and `10007`) repeat the exact same draws. `pool` then warns `repeated_seed`, and an assurance is `incomplete` with that reason. Seeds that differ by a multiple of 1009 modulo 10,000 reuse the same draws some trials apart, which `pool` does not detect; the smallest such difference within 100 trials is 90, so seeds taken from 90 consecutive values, such as 1 to 90, avoid it. Faults without a chance do not depend on the seed. `perturb run --seed N` overrides the definition's seed, and the record's design shows the seed used.
- **Runs that do not influence each other.** Perturb cannot see state shared between runs: a cache, a rate limit, conversation history, or a test system that is not reset. Run batches one after another against a deployment with headroom.
- **No drift.** A provider can update a model behind the same deployment name. Runs from different days may sample different systems; pool runs from one window.
- **A number of runs fixed in advance.** Pooling until the interval looks good invalidates the interval. Decide the number of runs before looking at their results.

The last three cannot be checked from the records. When they are in doubt, report the runs separately.

## Paired comparison

Two records of one definition share the seed, so trial `i` has the same fault schedule on both sides and, when the host picks its task from the trial number, the same task. `compare` therefore also pairs each evaluable treatment with the one of the same trial (in pools, the same seed and trial) and reports the pairs in `comparison.json` under `paired`: how many failed on both sides, only before, only after or on neither. The paired interval is Newcombe's (1998) method 10 for paired data, and `mcnemar_p` is the exact McNemar test, a binomial test on the pairs that changed.

Pairing removes the variation between tasks that fail under both variants. In the test `test_pairing_detects_a_change_the_unpaired_interval_cannot`, 48 of 100 treatments fail before and 40 after; the 40 are a subset of the 48, so 8 tasks recovered and none got worse. The unpaired Newcombe interval, −21.3 to +5.7 points, includes no change. The paired interval, −13.5 to −2.3 points, does not, and the exact McNemar p-value is 0.0078.

Read the paired result with care:

- It assumes that pairs are independent of each other; trials within a pair may be correlated, which is the point.
- It means more than the unpaired result only when trial `i` is the same task on both sides. If every trial runs the same task, pairing matches schedules only, and the paired interval is no more informative.
- Pairs need an evaluable treatment on both sides. A trial excluded or suppressed on either side drops out; `pairs` says how many remain, and `attrition` warns.
- For deterministic runs (`method` is `exact`) the paired verdict is the sign of the difference, without an interval or p-value.
- The verdict comes from the interval. Near the boundary, the interval and the McNemar p-value can disagree; neither excuses a failure in the later run, which still fails the gate.

## Performance measurements

Measured on 2026-12-25 on one shared workstation: Windows 11 Enterprise (NT 10.0.26300), Intel Core Ultra 7 165H with 22 logical processors, 64 GB of memory, mains power, Balanced power plan, CPython 3.12.13 and .NET 10.0.16 Release builds. Nothing isolated the CPU from other work; the code editor used about one core. One earlier attempt overlapped another project's test run and gave numbers about twice as high, so it is not reported. Each benchmark ran three times in a row, and the repetition check at the end once. The tables give the median of the three runs and, for the main figures, the range.

Reproduce with:

```powershell
python benchmarks\python_pairs.py
dotnet run --project dotnet\Bench -c Release -- 10000
.venv-agents\Scripts\python benchmarks\agent_overhead.py 500
dotnet run --project benchmarks\AgentOverhead -c Release -- 500
python conformance\repeat.py --seconds 180
python conformance\soak.py --seconds 7200 --window 60
python conformance\limits.py
```

### Engine cost per pair

A pair is one control arm and one treatment arm. Each arm makes one lightweight read, with no injected sleep, I/O, definition parsing or report writing. Four modes are compared: **bare** calls the function directly, without Perturb; **disabled** goes through the host's bypass when no session exists; **observe** runs the engine with a rule that never fires, so the treatment is Not Exercised; **inject** replaces the read in every treatment. Each mode runs 1,000 warm-up pairs, then 10,000 measured pairs, each a full run of one trial.

| Runtime / mode | p50 / p95 / p99 µs per pair | Wall / CPU ms for 10,000 pairs | Pairs/s | Memory, bytes* |
|---|---:|---:|---:|---:|
| Python bare | 0.4 / 0.5 / 0.6 | 6.6 / ~0 | 1,506,000 | 480 |
| Python disabled | 0.6 / 0.7 / 0.9 | 8.0 / ~0 | 1,243,000 | 680 |
| Python observe | 166.0 (150.7–222.8) / 302.2 / 482.2 | 1,811.9 / 1,750.0 | 5,519 | 9,638 |
| Python inject | 172.9 (172.1–195.6) / 356.1 / 562.7 | 2,039.5 / 1,984.4 | 4,903 | 9,638 |
| .NET bare | 0.2 / 0.3 / 1.2 | 12.8 / ~0 | 783,000 | 144 |
| .NET disabled | 0.1 / 0.2 / 0.9 | 1.8 / ~0 | 5,507,000 | 144 |
| .NET observe | 42.4 (40.9–46.7) / 91.6 / 184.8 | 521.5 / 625.0 | 19,176 | 8,864 |
| .NET inject | 39.8 (35.2–41.2) / 75.0 / 155.8 | 437.7 / 515.6 | 22,846 | 8,824 |

*Python: peak traced bytes in a separate 1,000-pair pass. .NET: bytes allocated per pair. The two are not comparable. The .NET working set grew by 0.5 to 1.2 MB over the 10,000 injected pairs. CPU time is process-wide with a resolution of 15.6 ms, so ~0 means below that resolution, not no work. A replacement skips the real read, so inject can cost less than observe.*

A run's fixed setup (checking the definition against the host, building the manifest) is paid once per run, not once per trial. With 100 trials per run, the mean cost per pair was:

| Runtime | Observe µs per pair | Inject µs per pair |
|---|---:|---:|
| Python | 127.8 (121.3–137.6) | 117.5 (106.0–129.1) |
| .NET | 16.9 (15.9–17.0) | 15.0 (14.8–15.8) |

Compared with 0.1.0, which measured 66.6 µs (Python) and 34.8 µs (.NET) for an observed one-trial pair on the same machine, 1.0.0 does more work. Each arm runs as a separate task under its deadline, so that a hung arm ends as Aborted, and host and adapter defects are latched; each run also records provenance. In Python a one-trial pair costs about 100 µs more than before; the difference has not been attributed further. Two .NET defects found while taking these measurements were fixed: each arm waited for a thread-pool hop after cancelling its deadline timer, and JSON serialization used reflection, which was slower than generated code and failed in apps that turn reflection-based serialization off. Before those fixes, the observed one-trial pair took about 135 µs.

### Cost on a real agent turn

Each turn is one Microsoft Agent Framework run: two Chat Completions answered in-process by a scripted model through the real OpenAI SDK, and one tool call. Perturb's share is observe minus bare. The modes match the engine benchmark: observe adds the tool middleware and the HTTP fault handler inside a trial with a rule that never fires, and inject replaces the tool's result on every turn. 50 warm-up turns, then 500 measured turns.

| Runtime | Bare p50 / p95 ms | Observe p50 / p95 ms | Inject p50 / p95 ms |
|---|---:|---:|---:|
| Python, `agent-framework-core` 1.29.0 | 6.67 (6.62–7.98) / 8.82 | 6.65 (6.49–6.99) / 9.65 | 7.06 (6.42–9.69) / 12.09 |
| .NET, `Microsoft.Agents.AI` 1.29.0 | 0.97 (0.60–1.12) / 1.62 | 0.82 (0.61–0.83) / 1.29 | 0.55 (0.54–0.63) / 1.00 |

In both languages the difference between bare and observe is smaller than the spread between runs, so on this machine the time Perturb adds to a framework turn could not be separated from noise. For scale, the engine benchmark above puts the engine's median cost at about 20 µs (.NET) and 80 µs (Python) per arm, and the adapters add their own work on top. In the live runs on the [integrations page](integrations.md#live-results), the average arm took 6.6 to 14.6 s, depending on the run.

### Concurrency, large traces and repetition

Eight concurrent workers each ran 25 pairs, and each arm recorded 1,800 marks, 720,600 events in all: Python took 3.11 s (3.07–3.63) and .NET 0.66 s (0.52–0.68). This measures independent runs side by side, not parallel work inside one arm.

`python conformance\repeat.py --seconds 180` ran the refund definition with 100 trials through a new CLI process per batch, alternating Python and .NET. In 180.83 s each runtime ran 116 batches, 11,600 pairs, and every record matched the first one apart from its provenance manifest. This checks that results repeat across processes; [long runs](#long-runs) check memory and latency inside one long-lived process.

### Long runs

`python conformance\soak.py --seconds 7200 --window 60 --out artifacts\soak-long` runs both SDKs side by side for two hours, each in one long-lived process ([`benchmarks/soak.py`](../benchmarks/soak.py) and `dotnet/Bench soak`). Each iteration runs every definition in `experiments` in both variants (four until the cart was added in 1.4.2), requires every record to equal the first of its kind apart from the manifest, then writes the report of one broken-versus-fixed comparison and reads its record back. Once per window each process collects garbage and samples itself: retained memory (Python: live interpreter memory blocks; .NET: managed heap bytes after a full, compacting collection), peak resident memory, processor and wall time per iteration, and work that finished runs left behind. The first window is warm-up; the budgets compare the first and last thirds of the remaining windows:

| Budget | Python | .NET |
|---|---|---|
| Growth of retained memory | 20,000 blocks | 4 MiB |
| Growth of peak resident memory | 64 MiB | 64 MiB |
| Median processor time and median wall time per iteration, last third over first third | at most 2× | at most 2× |
| Work left behind | no asyncio task; no new thread | no new timer; at most 16 more threads and 64 more handles |

Wall time per iteration is mostly timer waits: the `rag` definition delays a call by 1 ms in every treatment that reaches it, and on Windows such a wait took 13.4 ms on average. Processor time is the better measure of Perturb's own work. `scripts/qualify.py` runs the same check for 40 s with 5 s windows. That catches only fast leaks; the longer the run, the slower the leak it can show.

The samples show a leak before a budget does. In the first ten-minute calibration run the Python object count grew by exactly 33 per window, whatever the number of iterations. The cause was the harness's own memory probe, which declared a `ctypes` structure on every call; `ctypes` caches the pointer type of each one forever. The probe is fixed. Even with that leak, the run on the development machine (7,312 Python and 7,756 .NET iterations, 120,544 runs) held every budget: retained memory grew by 577 blocks in Python and shrank by 254 KB in .NET, peak resident memory grew by under 1.4 MiB, and the processor-time ratios were 1.06 and 0.98.

The two-hour run, on commit `74baa3c` from 02:28 to 04:28 (UTC+9) on 2026-12-26, held every budget. `experiments` then held four definitions, so each iteration ran eight records:

| | Python 3.12.16 | .NET 10.0.16 |
|---|---:|---:|
| Windows of 60 s | 120 | 120 |
| Iterations | 85,105 | 89,556 |
| Runs | 680,840 | 716,448 |
| Growth of retained memory, first third to last | −119 blocks | −327,624 bytes |
| Growth of peak resident memory | 0.24 MiB | 2.46 MiB |
| Median processor time per iteration, last third over first | 1.00 | 1.00 |
| Median wall time per iteration, last third over first | 0.98 | 0.98 |
| Highest 99th-percentile wall time of a late window | 108.8 ms | 101.5 ms |

The machine was not quiet. For most of the two hours it also built and tested both SDKs and ran `conformance/compare.py` and the adapter tests, so absolute wall times include that contention. The budgets compare the first and last thirds, and those stayed level under the same varying load. Samples read during the run showed a median wall time of about 90 ms per iteration in Python and 85 ms in .NET, and peak resident memory of about 38.5 MiB and 77 MiB. A later `scripts/qualify.py` soak overwrote the per-window samples, which went to the same folder, so only the summary above remains. `soak.py` now takes `--out` for that reason.

### The largest record

`python conformance\limits.py` makes each SDK write the largest record a run can produce, then read the other SDK's: 100 trials, every label at 64 characters, 256 metrics per arm, the most manifest text a host can record, and traces within one event of the 2,048-event cap, 409,500 events in all. The two records must match apart from the manifest. On the development machine:

| | Python | .NET |
|---|---:|---:|
| Record | 79,368,171 bytes, 75.7 MiB | 79,368,168 bytes |
| Run, then write the report | 1.15 s, 1.42 s | 0.39 s, 1.03 s |
| Peak resident memory of the writing process | 791 MiB | 930 MiB |
| Read the other SDK's record | 2.40 s | 1.16 s |
| Peak resident memory of the reading process | 378 MiB | 299 MiB |
| Report | 79.4 MB; opened in 1.3 s | 79.4 MB; opened in 1.4 s |

The record is 79% of the readers' 96 MiB limit. Both reports rendered in Chromium with an 86 MiB JavaScript heap. Before 1.2, Python indented `run.json`: a run with the same traces and no extra metrics took 110 MB, which no reader accepted.

`perturb.dev/v3` injections carry `call`, `stop` and `exposure`, so the densest v3 record has more values per event than any v1 record. `limits.py` therefore also writes one in each SDK: sixteen rules with `limit: 256` on one write (fifteen custom kinds whose handlers continue, then `response_loss`), 113 writes per arm and marks up to 2,048 events, 409,600 events in all. The workload reports every custom effect as `ineffective`, the longest exposure, so each treatment is Not Exercised with fifteen `unexposed-N` issues. Both SDKs wrote 88,469,409 and 88,469,406 bytes (84.4 MiB, 88% of the limit), identical apart from the manifest, and each read the other's in 3.3 s (Python) and 1.5 s (.NET). The record holds 2,667,827 commas. With `call` and `stop` only, it was 83,972,405 bytes (80.1 MiB) with 2,485,627 commas, and the readers' pre-decode allowance, which assumed five values per event (2,125,312 commas), refused it; the allowance grew to seven per event and, with `exposure`, to eight: seven between the fields of a v3 injection and one after it (3,354,112 commas).

Since facts ([ADR 0026](adr/0026-facts-and-obligations.md)), each arm of that record also reports 64 facts, the most an arm can hold, with a 64-character role and every slot at its maximum, and 31 `count` checks decide over them, so every row carries 64 facts and 31 decisions. Both SDKs wrote 91,199,716 and 91,199,713 bytes (87.0 MiB, 91% of the limit), identical apart from the manifest, and each read the other's in 4.7 s (Python, 0.46 GB peak) and 2.4 s (.NET, 0.37 GB). It holds 2,807,933 commas and 430,460 opening braces; the allowance adds 9 values per fact and 4 per decision (3,497,360 commas) and one brace for each (434,416).

Since outages ([ADR 0030](adr/0030-outages-and-virtual-time.md)), the record's definition declares a domain, so every event states the arm's virtual time, and each arm first waits 86,399,999 virtual ms so that every later time has eight digits. Both SDKs wrote 97,753,464 and 97,753,461 bytes (93.2 MiB, 97% of the limit), identical apart from the manifest, in 3.3 s (Python) and 1.1 s (.NET), and each read the other's in 5.1 s (Python, 0.51 GB peak) and 2.4 s (.NET, 0.37 GB). It holds 3,217,534 commas and 430,461 opening braces. That is within the earlier allowance too, because the control rows hold few injections, but a timed injection has eight values between its fields, so the allowance is now nine values per event (3,906,960 commas). The record left 2,909,832 bytes (2.8 MiB) below the readers' limit then: a field added to every event of a `v3` record had about 7 bytes left.

Since [ADR 0058](adr/0058-record-limit.md), a `perturb.dev/v3` record or `explore.json` may take 128 MiB and a `v1` record keeps 96 MiB. The same densest record is 73% of its limit, which leaves about 35 MiB, 89 bytes per event, and the 79% `v1` record is unchanged. `limits.py` now also runs `typescript/bench/large.ts`, which writes the same two records: each SDK reads the next one's record (Python the .NET one, .NET the TypeScript one, TypeScript the Python one), the three must be equal apart from the manifest, and each fails the gate above 90% of its version's limit.
