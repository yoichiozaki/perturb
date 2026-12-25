# 0007 — A verdict field in v1 records

**Accepted for 1.1.0.** Every `perturb.dev/v1` record that a 1.1 SDK writes has a top-level `verdict`: `passed`, `violation` or `incomplete`. It is the CLI exit code as a word (0, 1 and 3), derived from the rows by the same rule in both languages. Readers recompute it and reject a record whose verdict differs. Readers also accept v1 records without it, because 1.0.0 wrote them that way.

## Why

Review finding R4 asked for a result that CI systems and dashboards can read without re-deriving it. Before this change, a consumer had three options, and each was wrong in some case:

- Treat any non-`Passed` row as failure. This mixes a violated check with a stopped run or missing evidence, which the exit codes keep apart.
- Look only at treatments. This misses a failed control, which suppresses its treatment and leaves the run incomplete rather than passed.
- Count rows. A run that stopped early has fewer rows than planned and must not pass, however clean its rows look.

The verdict states the one answer the CLI gives, in the record itself.

## Why readers verify it

A record is evidence. A field that readers trusted without checking would let an edited record claim `passed` over Failed rows, and every downstream consumer would believe it. Both readers already recompute every row's outcome from its trace and metrics; recomputing the verdict adds one comparison. `conformance/compare.py` requires both CLIs to write the same verdict for every scripted run and both readers to reject forged ones.

## Why not a new contract version

The compatibility policy asks for a new contract version when a definition or record gains a required field. This field is derived: it adds no evidence and changes no meaning, and readers do not require it. A new version (`perturb.dev/v2`) would relabel every record and every embedded design for a summary that readers can compute anyway, and would make 1.1 records incomparable with 1.0.0 records of the same definition without a migration step.

The cost of the chosen design is forward compatibility: a 1.0.0 reader rejects a 1.1 record, because readers reject unknown fields. 1.0.0 was never published to a package registry, so no deployed reader exists. The [compatibility notes](../compatibility.md#contract-versions) state this. Any later field will need a new contract version, because from 1.1 on, published readers will exist.

## Migration

- Records written by 1.0.0 stay valid. Re-emitting one (`report`, `document()` or `ToJson()`) adds the verdict and changes nothing else. [`conformance/corpus/v1`](../../conformance/corpus/v1) freezes such records, and both test suites check exactly this.
- `v1alpha1` records keep their original shape and must not contain a verdict.
- `run.verdict` (Python) and `run.Verdict` (C#) return the value for SDK runs. `exit_code(run)` and `run.ExitCode` now map from it.

## Rejected alternatives

- **Put the verdict in the manifest under `perturb.verdict`.** The manifest is provenance, excluded from run equality and never verified, so a forged value would pass.
- **Rely on `stats.json`.** It is a derived file that a consumer may not have, and it describes treatments only, not whether the run passed.
- **Name the values after row outcomes (`Passed`, `Failed`).** A run is not an arm; `incomplete` covers Aborted, Infrastructure Error, Not Exercised, Inconclusive and suppressed trials, none of which is a row outcome on its own.
