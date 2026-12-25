# 0008 — Pooled runs and paired comparisons

**Accepted for 1.2.0.** `perturb pool` combines records of one definition that differ only in their seed into `pool.json`, and `compare` adds a `paired` object to `comparison.json`: discordant-pair counts, Newcombe's (1998) method 10 interval for paired data and an exact McNemar p-value. Neither changes a record, a definition, an existing field of `stats.json` or `comparison.json`, or an exit code.

## Why pool

A definition has at most 100 trials, so a single record cannot rule out a failure rate below 3.7% (0 failures in 100, 95% Wilson). Raising the limit would make one record, and one report, grow without bound, and it would not help a team that already has several runs. Pooling the records that exist bounds the rate with all of them: 0 failures in 500 pooled trials bound it to 0.76%.

## What a pool accepts

A pooled Wilson interval treats every evaluable treatment as an independent trial of one system. `pool` checks what the records can show and refuses the rest:

- **The executable design, apart from the seed.** A changed fault or check is a different experiment. The seed is the one field that should differ: it sets the chance draws.
- **The variant.** Broken and fixed runs are different systems.
- **The host's manifest entries.** The model, deployment, prompt fingerprint and commit are what a host records there. Entries that Perturb writes (`perturb.sdk`, `perturb.os` and so on) may differ, so runs from Windows and Linux CI, or from the two SDKs, pool.
- **At most 100 records**, so a pool holds at most 10,000 trials and its inputs stay within the reader limits that already apply to each record.

A repeated seed is a warning, `repeated_seed`, not an error, and only when a fault fires by chance: faults without a chance do not depend on the seed, so repeating it changes nothing. With chance faults, two records with one seed replay the same draws, and pooling them overstates the evidence about the schedule.

What the records cannot show is documented rather than checked ([pooling runs](../measurement.md#pooling-runs)): state shared between runs, provider drift between them, and pooling until the interval looks good.

`pool.json` nests the statistics in the `stats.json` shape and adds `runs`, `seeds`, `verdicts`, the worst `verdict` and `warnings`. The CLI exits with the worst record's code, so a pool never hides a failed run behind a good rate. `pool` refuses an output folder that holds `run.json`: deleting a record to avoid mixing outputs would destroy evidence, and leaving it would mix two invocations.

`run --seed N` was added to both CLIs with the pool, because the only other way to vary the seed was to edit the definition.

## Why pair

Trial `i` of two records of one definition has the same fault schedule, and, when the host picks its task from the trial number, the same task. The unpaired Newcombe interval ignores this, so tasks that fail under both variants widen it. Pairing by trial (by seed and trial in pools; the k-th record with a seed pairs with the k-th on the other side) counts only the pairs that changed. In the test case where 48 of 100 treatments fail before and 40 after, and the 40 are among the 48, the unpaired interval (−21.3 to +5.7 points) includes no change and the paired one (−13.5 to −2.3) does not.

### Method 10

Newcombe compared ten intervals for a paired difference ("Improved confidence intervals for the difference between binomial proportions based on paired data", *Statistics in Medicine* 17:2635–2650, 1998). Method 10 combines the Wilson intervals of the two marginal proportions with the phi correlation of the 2×2 table, continuity-corrected when it is positive. It has closed form, its limits stay inside [−1, 1], it avoids the zero-width and overshooting intervals of the Wald methods, and the paper reports coverage close to the profile-likelihood methods it recommends, which need iteration. It also reuses the Wilson intervals Perturb already computes, so the two languages share one more formula rather than an iterative solver whose stopping rules could drift apart.

The Python tests reproduce 17 of the 18 rows of the paper's Table III to four decimals, and the C# tests 8 of them; `conformance/compare.py` requires the two languages to write the same paired result for a pooled comparison of 80 pairs. The exception, (e, f, g, h) = (1, 97, 1, 1), prints a lower limit of 0.8736 for method 10 and 0.8737 for method 8. There eh < fg, so by the paper's definition no correction applies and the two methods must agree; the implementation gives 0.873672, so the printed 0.8736 looks like a typo in the table.

### McNemar

The exact McNemar test is a binomial test on the discordant pairs, computed with exact integers and rounded once. [ADR 0005](0005-contract-v1.md) rejected a two-proportion z-test because it is badly calibrated at the trial counts agents can afford; an exact test does not have that problem. The verdict still comes from the interval, which says how large the change could be. Near the boundary, the two can disagree.

### Deterministic runs

When both sides have at most one distinct pattern (`method` is `exact`), there is no sampling to describe, so the paired verdict is the sign of the paired difference, with no interval or p-value, as for the unpaired comparison.

## Compatibility

`comparison.json` and `pool.json` are derived files, not records, so no contract version changes. The C# `Comparison` record gained `Paired` as an init-only property, so its positional constructor, which [compatibility](../compatibility.md) lists, keeps its signature; a comparison built with that constructor has a null `Paired`. Consumers that reject unknown fields in `comparison.json` need to accept `paired`.

## Rejected alternatives

- **Raise the trial limit.** One record and one report would grow without bound, and existing runs could still not be combined.
- **Pool records with different host manifests and warn.** A pooled interval over two models describes neither model. Refusing is cheap to work around (record one model per pool) and hard to misread.
- **Bootstrap intervals.** They need a random generator whose output the two languages would have to reproduce bit for bit, for no gain that the closed-form intervals were shown to lack.
- **Replace the unpaired verdict with the paired one.** Existing gates read `verdict`; changing its meaning would change their results without a version change. The paired verdict sits next to it.
