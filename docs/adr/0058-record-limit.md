# 0058 - Room for v3: a 128 MiB record limit with a 90% gate

**Accepted.** A reader reads a `perturb.dev/v3alpha1` record or
`explore.json` up to 128 MiB and a `v1` or `v1alpha1` record up to 96 MiB, as
before; `conformance/limits.py` writes the densest record of each version in
all three runtimes and fails when it takes more than 90% of its version's limit
([#74](https://github.com/yoichiozaki/perturb/issues/74)). This amends
[ADR 0048](0048-search-record-bounds.md), whose search now stops at 128 MiB.

## Context

- The densest `v3alpha1` record that a run can write took 97,753,464 bytes
  (93.2 MiB), 97% of the 96 MiB every reader accepted and 2,909,832 bytes, about
  7 bytes per event, below it ([1.16 review](../reviews/1.16.0.md)). The 2.0
  roadmap adds `registered`, `complete`, a fact's `call` and redelivery to
  `v3` records; any one of them per event would let a run write a record that
  no reader takes, which breaks the contract's promise that every record a run
  can write is readable.
- The `v1` record is frozen at 75.7 MiB (79% of 96 MiB). Nothing it holds will
  grow.
- `limits.py` measured Python and .NET only. TypeScript had no large-record
  benchmark, so its writer could diverge or its reader refuse the densest record
  unseen.
- The gate only failed a record past the limit, so it reported the record at
  97% as passing: the warning came only when a change had already broken the
  promise.

## Decision

- **Two limits.** Every reader reads at most 128 MiB of a record
  (`RECORD_LIMIT` in Python and TypeScript, `Run.ByteLimit` in C#). After
  decoding it, a reader refuses a record over 96 MiB that is not
  `perturb.dev/v3alpha1` (`V1_RECORD_LIMIT`, `Run.V1ByteLimit`): "Record too
  large: only a perturb.dev/v3alpha1 record may exceed 96 MiB" in Python and
  TypeScript, "Only a perturb.dev/v3alpha1 run may exceed 96 MiB." in C#. The
  record's whole length counts, whitespace included.
- **Explorations.** Only `v3alpha1` explorations are read, so `explore.json`
  takes 128 MiB (`Exploration.ByteLimit` in C#). Its pre-decode allowances are
  proportional to its length and do not change.
- **The search bound.** A `v3alpha1` search stops before a candidate would take
  its compact `explore.json` past 128 MiB, and counts the rest in
  `omitted.size` as [ADR 0048](0048-search-record-bounds.md) states.
- **Memory.** A reader still holds the whole record. In proportion to the
  0.51 GB Python took for 93.2 MiB, a 128 MiB record would take about 0.7 GB;
  `limits.py` still fails a reader that needs more than 2 GiB for the densest
  record.
- **A 90% gate in three runtimes.** `limits.py` runs `benchmarks/large.py`,
  `dotnet/Bench large` and the new `typescript/bench/large.ts`, which write the
  same records. Each reads the next one's record, the three records must be
  equal apart from the manifest, and each must take at most 90% of its version's
  limit. A benchmark states that limit, and the three must state the same.

## Consequences

- The densest `v3alpha1` record (93.2 MiB) takes 73% of its limit, leaving
  about 35 MiB, 89 bytes per event, for the fields the 2.0 roadmap adds. The
  90% gate fails once a change adds about 22 MiB, 56 bytes per event, while
  12.8 MiB still separate the record from the limit.
- A `v3alpha1` record between 96 and 128 MiB is refused by a 1.x reader. No
  run wrote one before this change, so every record a 1.x release wrote reads
  as before, and a `v1` record keeps its 96 MiB limit in every reader.
- `Run.ByteLimit` and `Exploration.ByteLimit` grow from 100,663,296 to
  134,217,728. A C# caller that used `Run.ByteLimit` for a `v1` record's size
  uses `Run.V1ByteLimit`; a compiled caller keeps the constant it was compiled
  with, which reads every record it read before.
- A search near the limit records more candidates before `omitted.size`
  stops it.
- `conformance/soak.py` still measures Python and .NET only; the TypeScript
  engine's memory, latency and leak budgets are open.
