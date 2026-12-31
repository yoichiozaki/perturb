# Perturb for .NET

`Perturb` is a managed .NET 10 library. `Perturb.Cli` is a separate .NET tool.
Neither needs Python, a remote service or credentials at runtime.

## Local experiments

After installing the tool, use an empty working directory:

```powershell
perturb init
perturb validate experiments
perturb run experiments\refund.json --dry-run
perturb run experiments\refund.json --variant broken --out before
perturb run experiments\refund.json --out after --manifest build=ci-1234
perturb replay before\run.json
perturb report after\run.json --out review
perturb compare before\run.json after\run.json --out comparison
perturb run experiments\refund.json --seed 7 --out after7 --manifest build=ci-1234
perturb pool after\run.json after7\run.json --out pooled
perturb explore experiments\refund.json --variant broken --depth 2 --out found
```

The broken run deliberately exits 1: a lost acknowledgment caused two ledger entries.
The default fixed run reconciles against the ledger and exits 0. Invalid input exits 2.
`replay` prints recorded events without running a scenario. `report` and `compare`
return the displayed run's exit status. Compare only runs with the same executable definition.
Reports contain `run.json`, `junit.xml`, `stats.json` and a standalone `report.html`;
`compare` also writes `comparison.json` with the change in failure rate, its Newcombe
95% interval, and a paired analysis of the trials both runs share. The default output
directory is `perturb-out`. `pool` combines records of one definition that differ only in
their seed (`run --seed N`) into `pool.json`, so more than 100 trials can bound a rare
failure; with `--before`, it also compares two pools. Its default output directory is
`perturb-pool`, and it exits with the worst record's status. `explore` puts `fail`,
`timeout` and `response_loss` on every call the agent makes, and the definition's other
faults on every call of their operation, alone and up to `--depth` at a time (default 2,
at most `--budget` runs, default 256). It writes `explore.json`, `explore.html` (a
standalone report with a fault map and the traces of every candidate), a JUnit `junit.xml`
with a failed testcase per finding and, for each minimal
fault set that breaks a check, `finding-N.json`, a definition that reproduces it; it
exits 1 when it finds one and 3 when the budget ends the search first. Its default output
directory is `perturb-explore`.

Runs follow the `perturb.dev/v1` contract. Each arm is aborted with the issue `deadline`
when it exceeds `deadline_ms` (default 300000). Repeat `--manifest KEY=VALUE` on `run`, or on
`explore` of a `perturb.dev/v3alpha1` definition, to record
up to 32 host labels, such as a build or model revision, next to the automatic
`perturb.*` entries. The manifest is provenance, not evidence: it never affects
run equality or two-run comparisons, while `pool` requires identical host manifest entries
across pooled runs (only `perturb.*` entries may differ). Definitions and records in the previous `perturb.dev/v1alpha1`
contract remain readable; `validate` marks them as legacy, and `run` executes them under
the current contract.

`--dry-run` validates without executing or writing artifacts. Set `PERTURB_STOP=1`
to abort cooperatively. This is not a rollback mechanism.

## Host API

```csharp
using Perturb;

var runner = new Runner(ScenarioRegistry.BuiltIns());
var plan = runner.Parse(File.ReadAllText(@"experiments\refund.json"));
var run = await runner.RunAsync(plan, "fixed", CancellationToken.None,
    new Dictionary<string, string> { ["build"] = "ci-1234" });
File.WriteAllText("run.json", run.ToJson());
Console.WriteLine(Statistics.Compute(run).ToJson());
run.AssertPassed();
```

`Comparison.Compute(before, after)` returns the same comparison as `perturb compare`,
`Pool.Compute(runs)` and `Reports.WritePool(after, directory, before)` the same pool as `perturb pool`, and
`runner.ExploreAsync(plan, variant, depth, budget)` and `Reports.WriteExploration(exploration, directory)` the same
search as `perturb explore`, and `Exploration.Parse(bytes)` verifies a `perturb.dev/v3alpha1` `explore.json` by
replaying its search, as `perturb verify-search` does. `SearchComparison.Compute(before, after)` and
`Reports.WriteSearchComparison(before, after, directory)` compare two such searches as `perturb compare-search`
does, failing only on a new finding ([guide](../docs/guide/explore.md#compare-two-searches-in-a-pull-request)).
`Experiment.Fingerprint(content)` returns a short SHA-256 label for a prompt or model
configuration to record in the manifest instead of the content itself.

For a private target, create `new ScenarioRegistry()` and call
`Register(target, operations, variant => new MyScenario(variant))`. The operations
dictionary maps exact names to `OperationKind.Read`, `Write`, or `Call`. The factory
must return a fresh `IScenario` for every arm. The runner awaits `DisposeAsync` after
each arm, including on cancellation. Register all targets before sharing a runner.

Implement `Task<IReadOnlyDictionary<string,int>> ExecuteAsync(Trial trial,
CancellationToken cancellationToken)`. Use `trial.Mark` for business milestones.
`ReadAsync` accepts a string-producing delegate, or a typed delegate and replacement
converter; a converter whose value would equal the real one throws
`UnchangedException` (`perturb.dev/v3alpha1` only), and the read then runs with the
`replace` recorded ineffective. `WriteAsync` requires `Task<Receipt<T>>`: set `Committed` only for a
newly observed commit, not a successful retry, and return `Receipt<T>.Unknown(value)`
when the host cannot tell (`perturb.dev/v3alpha1` only). `CallAsync<T>` is an opaque boundary.
Await all tasks, never nest operations in a hook, and pass the supplied cancellation
token to the underlying action. Catch `InjectedFault` for simulated disruptions;
do not swallow real cancellation or `ExperimentStoppedException`. An adapter should
translate the latter into its framework's terminate signal. The arm is recorded as
`Aborted` even if host code swallows it. At the deadline, the token is cancelled and
work that has not stopped one second later is abandoned; its later operations fail.
Return independent integer measurements.

`Runner` accepts optional named `FaultHandler` delegates (`IReadOnlyDictionary<string, FaultHandler>`),
named `Evaluator` delegates (`IReadOnlyDictionary<string, Evaluator>`) matching `{"kind": "evaluator", "name": ...}` checks,
and a `stop` predicate. Parse custom faults with `runner.Parse`.
Handlers return `FaultEffect.Continue` or `Fail`; evaluators return `true`,
`false` or `null` (insufficient evidence). Run concurrent operations with `trial.GatherAsync`
and reorder them deterministically with the built-in `defer` fault. The `Perturb.Adapters`
namespace provides async HTTP/protocol handlers (`FaultHttpHandler`, `McpTools`, `McpWireHandler`, `A2AWireHandler`)
with zero vendor dependencies. Extensions are trusted host code.
Use short, non-sensitive labels for targets, operations, marks, agents and metrics.

## From the repository root

```powershell
dotnet test dotnet\Perturb.Tests
dotnet pack dotnet\Perturb -c Release
dotnet pack dotnet\Perturb.Cli -c Release
dotnet run --project dotnet\Bench -c Release -- 10000
```

The benchmark times two reads per sample after warm-up. Bare reads call the
operation directly; disabled reads use an application-level bypass. Observe and
inject run full control/treatment pairs: a zero-chance rule intentionally yields
`Not Exercised`, while a replacement rule must pass. Measurements exclude parsing
and reporting. CPU and resident memory are process-wide, not per-operation limits.
