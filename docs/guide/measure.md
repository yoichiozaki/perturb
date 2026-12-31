# Failure rates, comparisons and pools

A run is a sample. These tools state which failure rate a pass rules out, compare two runs and pool several runs of one definition ([measurement](../measurement.md) gives the statistics).

## A pass states the failure rate it rules out

Twenty clean treatments pass an agent that fails one trial in twenty 36% of the time. A `v3alpha1` definition can state how its trials sample and which failure rate a pass must rule out, so that a run too small to rule it out does not pass ([contract](../../spec/contract.md#sampling-and-tolerance), [ADR 0027](../adr/0027-sampling-and-tolerance.md)):

```json
"sampling": "independent",
"tolerance": 500,
"confidence": 9500
```

`independent` says that trials are independent samples of one system, such as a live model; `scripted` says they follow one scripted path, so a pass rules out no failure rate and no interval is given. `tolerance` (basis points, 500 is 5%) needs `independent`, and `confidence` (default 9500) needs a tolerance. A failure is any failed check. The record then has `assurance`, and the run's verdict, exit code and `passed` follow it: 5% at 95% needs 59 failure-free evaluable treatments, so 20 clean ones exit 3 (`too_few`). The dry run says so before anything runs:

```sh
perturb run experiments/outage/outage-20.json --dry-run
#   sampling: independent; at most 5.00% failures at 95.00% confidence needs 59 evaluable treatments, and this run plans 20
#   a run alone is incomplete (too_few): pool at least 3 complete runs with seeds distinct modulo 10,000, or plan more trials
perturb run experiments/outage/outage.json --variant broken     # exit 1: refunds twice in 4 of 59
perturb run experiments/outage/outage.json --variant fixed      # exit 0
#   Assurance: at most 5.00% failures at 95.00% confidence needs 59 evaluable treatments; 59 evaluated, 0 failed: passed
perturb run experiments/outage/outage-v1.json --variant broken  # exit 0: v1 claims no rate
```

Three 20-trial runs with different seeds pool to 60 treatments, and `perturb pool` judges them by the definition's tolerance; it refuses `--bound` for a definition that declares its sampling, and two records whose seeds agree modulo 10,000 are `repeated_seed`. `assert_passed` / `AssertPassed` explain the assurance, JUnit adds a testcase `assurance`, and Python `Run.assurance` / C# `Run.Assurance` hold it. Perturb cannot check that trials are independent: that is the host's statement, and the record keeps it. Exploration refuses independent trials, because a search enumerates fault schedules rather than sampling them.

## Compare two runs

`perturb compare before.json after.json --out DIR` in either CLI, `report(after, directory, before)` in Python and `Reports.Write(after, directory, before)` in C# write `comparison.json` and a side-by-side report. Both records must come from the same executable definition. The comparison gives each run's treatment failure rate with a 95% Wilson interval, the difference, and a 95% Newcombe interval for the difference. When both runs have at most one distinct outcome pattern, as deterministic runs do, the verdict is the sign of the difference and no interval is given (`method` is `exact`). A definition that declares its sampling chooses instead: `scripted` compares exactly and `independent` by the intervals, and when either side evaluated fewer treatments than planned an improvement is `insufficient`. Both intervals assume independent trials. `warnings` flags a run that stopped early and treatments that were planned but not evaluated. The exit code is 0 only when the "after" run fully passed; a narrow interval never excuses a safety violation.

`paired` in `comparison.json` (`Comparison.Paired` in C#) pairs each evaluable treatment with the one of the same trial on the other side, which ran the same fault schedule: it counts pairs that failed on both sides, only before, only after and on neither, and gives Newcombe's paired interval for the difference, an exact McNemar p-value and its own verdict. When the host runs the same task in trial `i` of both variants, pairing removes the variation between tasks and can detect a change that the unpaired interval cannot ([paired comparison](../measurement.md#paired-comparison)).

## Pool runs

A definition has at most 100 trials. To bound a rarer failure, run it several times with different seeds (`perturb run ... --seed N`) and pool the records:

```powershell
perturb pool runs\1\run.json runs\2\run.json runs\3\run.json --out pooled
perturb pool after\1\run.json after\2\run.json --before before\1\run.json before\2\run.json --out pooled
perturb pool runs\1\run.json runs\2\run.json runs\3\run.json --bound 100 --out pooled
```

`pool.json` gives the number of runs, their seeds and verdicts, the worst verdict, the summed treatment statistics with one Wilson interval, and warnings; with `--before`, `comparison.json` compares the two pools, pairing treatments by seed and trial. The records of a pool must share the executable definition apart from the seed, the variant, and the manifest entries that the host wrote, so record the model, prompt and commit there; `perturb.dev/v3alpha1` records must also have registered the same operations and kinds. The exit code is the worst record's. With `--bound BP` (basis points, 10 to 9999, so `100` is 1%) and optionally `--confidence BP` (5000 to 9999, default 9500), `pool.json` adds `assurance`: the evaluable treatments needed to rule out that failure rate, how many were evaluated and failed, and a verdict with a reason (`failure`, `attrition`, `repeated_seed`, `too_few` or `uniform`). The exit code then follows that verdict, so a pool too small for the bound exits 3 even when every run passed.

A definition that declares its sampling owns this gate: `--bound` is refused, a pool of independent runs gets the assurance of the declared tolerance and its verdict, and a pool of scripted runs gets none. In code: Python `pool(runs, bound=None, confidence=9500)`, `comparison(before_runs, after_runs)` and `report_pool(after_runs, directory, before_runs, bound=None, confidence=9500)` in `perturb.reporting`; C# `Pool.Compute(runs)`, `Pool.Compute(runs, bound, confidence)`, `Assurance.Evaluate(...)`, `Comparison.Compute(beforeRuns, afterRuns)` and `Reports.WritePool(afterRuns, directory, beforeRuns)` or `Reports.WritePool(afterRuns, directory, beforeRuns, bound, confidence)`. A pool's interval and assurance hold only if the runs are independent samples of one system; [pooling runs](../measurement.md#pooling-runs) lists what that requires and how the assurance is decided.

## Predeclare a campaign

When omitted work must not disappear from the decision, declare its aliases and
the system and dataset revisions before running it:

```shell
perturb plan-campaign experiments/outage/outage.json --task task1 --replicates 1 \
  --system refund --revision fixed --dataset synthetic --version v1 --out plan.json
perturb run experiments/outage/outage.json --variant fixed --out run \
  --manifest campaign=model-outage-tolerance --manifest task=task1 --manifest replicate=1 \
  --manifest system=refund --manifest revision=fixed --manifest dataset=synthetic@v1
perturb verify-campaign plan.json run/run.json --out campaign
```

The resulting `campaign.json` accounts for every declared cell and gives
explicit reasons when the result cannot pass. A missing record is not an
exclusion. The host must actually run each declared task and supply its aliases;
the plan does not establish that the samples are independent. Dataset `id` and
`version` are each limited to 63 characters so `id@version` fits the manifest
limit. See [the campaign contract](../../spec/contract.md#predeclared-campaigns).

Compare two verified campaigns only when their task/replicate/trial populations
match. Seeds are provenance, not identity:

```sh
perturb compare-campaign before/campaign.json after/campaign.json --out changes
```

The comparison refuses different campaign names or cell keys instead of
silently dropping work. It uses the same paired Newcombe interval and exact
McNemar test as ordinary paired comparison; non-evaluable cells count as
attrition.

The agent host can execute only the plan's declared cells and write their
campaign aliases into each record. This offline invocation uses the scripted
model and makes no endpoint request:

```sh
python integrations/agents/live.py --campaign agent-plan.json \
  --model scripted:chat --language python --variant fixed
```

The driver resolves the committed `agent-refund` definition by its campaign
name and digest. Verify the resulting `run.json` files with `verify-campaign`;
`table.py` only renders existing results and does not establish completeness.
