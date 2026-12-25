# 0010 — Exploring agents that vary

**Accepted for 1.3.0.** Exploration ([ADR 0009](0009-fault-exploration.md)) places faults only on calls that every trial made, counts each candidate's treatments, and judges a candidate by its treatments rather than by its run. `explore.json` gains `treatments` per candidate and a top-level `varied` list. No record, definition field or other output changes, and the explorations of the deterministic built-in agents are unchanged apart from the new fields.

## Why

A live or sampled model does not make the same calls every time. ADR 0009 assumed it did, and three things went wrong when it did not:

1. **Faults on calls that only some trials made.** The sites were the union of the calls of every arm, so a call that one trial in three made became a site, and its candidates missed in the other trials. They were incomplete, which is honest, but the search spent its budget on calls it could not test, and the reason was buried in `miss-` issues.
2. **No rate.** A candidate's verdict was its run's: one failing trial out of ten made a finding that looked exactly like one failing every trial. A reviewer could not tell a fault the agent always mishandles from one it mishandles when the model takes another path.
3. **Findings that were not the faults' doing.** A candidate's run re-runs the controls. If a control fails, because the model drifted with no fault at all, the run verdict is `violation`, and the search reported the candidate's faults as a finding and pruned every superset.

## Decision

1. **Explore where every trial goes.** A call is a site only when every arm in the set made it, after its own last injection: every control arm for the first candidates, every treatment arm of a passing candidate for its extensions. A write is committed when it committed in every arm. A call that only some arms made is not explored; it is listed in `varied` with how many trials made it and where it was seen (the controls, or the candidate whose treatments showed it), so the coverage gap is visible rather than silent.
2. **Count the treatments.** Each candidate has `treatments`: how many treatment arms passed, how many failed with every fault fired, and how many missed a fault. The observed failure rate of a finding is `failed / (passed + failed)`. The counts are integers, so the two SDKs write them identically; the report computes the rate.
3. **Judge the faults by the treatments.** A candidate is a `violation` only when a treatment failed with every fault fired. A failed control says nothing about the faults, and a treatment that missed a fault failed for another set of faults than the candidate's, so either makes the candidate `incomplete`, not a finding: its issues and evidence show what happened, and the exploration is `incomplete` unless it has a finding. `passed` still requires the whole run to pass.

On the deterministic built-in agents these rules change nothing: their controls repeat in every run, and a call one arm makes, every arm makes. `conformance/compare.py` still finds the same 58 findings in byte-identical files.

## The exit test

Both test suites explore the same scripted agent over three trials. It checks a policy only in trial 2, skips the lookup in trial 2's treatment as a sampled model may in any run, and in trial 3 retries a refund blindly when its acknowledgement is lost. The search reports the lost acknowledgement as a finding that failed in one of three trials; marks the two lookup candidates, whose fault missed the treatment that skipped the lookup, as incomplete with one miss each and does not extend them; and lists the policy check and the status read that trial 3 skips as varied, with no candidate on either. A second test makes a control fail once during the search: the candidate is incomplete, not a finding. Both suites compare their document with [`conformance/explore-varied.json`](../../conformance/explore-varied.json), which `conformance/compare.py` validates against the schema.

## Limits

- **A rate from a few trials.** `trials` sets the sample. With three trials, a finding that failed once has a wide interval, and a passing candidate may fail in the fourth. The report gives counts, not an interval; run the finding as an experiment with more trials, or pool runs ([ADR 0008](0008-pooled-and-paired-statistics.md)), before calling it a rate.
- **Varied calls stay unexplored.** A call the model makes in most trials but not all is not searched at all. Making the path deterministic, with a scripted or recorded model, is the way to cover it.
- **Paths that vary between arms.** A treatment can still miss when its model takes another path than its control did; the candidate is incomplete and is not extended, so the search does not go deeper on a fault the agent sometimes avoids.

## Rejected alternatives

- **A site when most trials made it.** A threshold is arbitrary, and the trials that skip the call would still miss, making the candidate incomplete anyway.
- **Placing faults per trial.** A definition's faults apply to every trial, and a finding has to be a definition that reproduces it; per-trial placement would need a new definition field.
- **Running the baseline several times to learn the paths.** It costs runs without changing the rule: a call is safe to target only when every trial of the candidate's own run makes it, which the run itself shows.
- **Keeping the run verdict for candidates.** It reported control drift as a fault set's finding and pruned its supersets.
