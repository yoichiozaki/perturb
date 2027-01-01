using System.Diagnostics;
using System.Text.Json;
using Perturb;

/// <summary>
/// The .NET counterpart of benchmarks/large.py: writes or reads the largest record a run can produce and prints what
/// it cost. conformance/limits.py runs both.
/// </summary>
internal static class Large
{
    private const int Long = 64;
    private static readonly string Agent = new('a', Long);

    public static async Task<int> RunAsync(string mode, string path)
    {
        var cost = mode switch
        {
            "write" => await WriteAsync(path, dense: false),
            "write-v3" => await WriteAsync(path, dense: true),
            "read" => Read(path),
            _ => throw new ArgumentException("Use large write DIR, large write-v3 DIR or large read RECORD.", nameof(mode))
        };
        using var process = Process.GetCurrentProcess();
        cost["limit_bytes"] = mode == "write" ? Run.V1ByteLimit : Run.ByteLimit;
        cost["peak_resident_bytes"] = process.PeakWorkingSet64;
        Console.WriteLine(JsonSerializer.Serialize(new Dictionary<string, object> { ["sdk"] = "dotnet" }.Concat(cost)
            .ToDictionary()));
        return 0;
    }

    private static readonly string Post = new('p', Long);
    private static readonly string[] Kinds = [.. Enumerable.Range(0, 15).Select(i => $"kind{i:00}".PadRight(Long, 'k'))];
    private static readonly string Role = new('f', Long);
    private static readonly Fact Most = new(Role, 255, 1_000_000, 255, 255, 255, 255);

    private static async Task<Dictionary<string, object>> WriteAsync(string directory, bool dense)
    {
        var registry = new ScenarioRegistry();
        registry.Register(new string('t', Long), dense
            ? new Dictionary<string, OperationKind> { [Post] = OperationKind.Write }
            : new Dictionary<string, OperationKind> { ["lookup"] = OperationKind.Read },
            _ => dense ? new Dense() : new Scenario());
        var runner = new Runner(registry, Kinds.ToDictionary(k => k, _ => (FaultHandler)((context, _) =>
        {
            Pending.Value!.Add((context.Attempt, context.Rule));
            return ValueTask.FromResult(FaultEffect.Continue);
        })));
        // Mirrors PLAN_V3 in benchmarks/large.py: v3 adds call, stop and exposure to injections, so its densest
        // record injects on almost every event, and the workload reports every custom effect as ineffective, the
        // longest exposure. Each arm also reports the most facts an arm can hold, every slot at its maximum, and 31
        // fact checks decide over them. It declares a domain, so every event records the arm's virtual time, and the
        // arm first waits until the clock has eight digits.
        var plan = runner.Parse(dense ? JsonSerializer.Serialize(new Dictionary<string, object>
        {
            ["apiVersion"] = Experiment.V3,
            ["sampling"] = "scripted",
            ["name"] = new string('l', Long),
            ["target"] = new string('t', Long),
            ["hypothesis"] = "The largest record stays readable.",
            ["trials"] = 100,
            ["seed"] = 0,
            ["max_calls"] = 256,
            ["faults"] = Kinds.Append("response_loss")
                .Select(k => new Dictionary<string, object> { ["operation"] = Post, ["kind"] = k, ["limit"] = 256 }),
            ["checks"] = Enumerable.Repeat(new Dictionary<string, object> { ["kind"] = "count", ["role"] = Role, ["max"] = 64 }, 31)
                .Prepend(new Dictionary<string, object> { ["kind"] = "min", ["metric"] = "reads", ["limit"] = 1 }),
            ["facts"] = new[]
            {
                new Dictionary<string, object>
                {
                    ["role"] = Role,
                    ["subject"] = new[] { 255, 255 },
                    ["revision"] = new[] { 255, 255 },
                    ["actor"] = new[] { 255, 255 },
                    ["unit"] = new[] { 255, 255 },
                    ["source"] = new[] { 255, 255 },
                    ["value"] = new[] { 1_000_000, 1_000_000 }
                }
            },
            ["domains"] = new Dictionary<string, string[]> { [new string('d', Long)] = [Post] }
        })
        // Mirrors PLAN in benchmarks/large.py.
        : JsonSerializer.Serialize(new Dictionary<string, object>
        {
            ["apiVersion"] = "perturb.dev/v1",
            ["name"] = new string('l', Long),
            ["target"] = new string('t', Long),
            ["hypothesis"] = "The largest record stays readable.",
            ["seed"] = 0,
            ["trials"] = 100,
            ["faults"] = new[] { new Dictionary<string, string> { ["operation"] = "lookup", ["kind"] = "replace", ["value"] = new('v', Long) } },
            ["checks"] = new[] { new Dictionary<string, object> { ["kind"] = "min", ["metric"] = "reads", ["limit"] = 1 } }
        }));
        long start = Stopwatch.GetTimestamp();
        // The most host provenance a record can hold, made of the characters Python's structure check counts.
        var manifest = Enumerable.Range(0, 32).ToDictionary(i => $"host{i:00}", i => new string("{[,"[i % 3], 128));
        var run = await runner.RunAsync(plan, new string('w', Long), manifest: manifest);
        double ran = Stopwatch.GetElapsedTime(start).TotalSeconds;
        if (dense)
        {
            string[] unexposed = [.. Enumerable.Range(1, Kinds.Length).Select(n => $"unexposed-{n}")];
            if (!run.Results.All(row => row.Arm == "control"
                    ? row.Outcome == "Passed" && row.Issues.Count == 0
                    : row.Outcome == "Not Exercised" && row.Issues.SequenceEqual(unexposed)))
                throw new InvalidOperationException("The densest record's arms did not end as designed.");
        }
        else run.AssertPassed();
        start = Stopwatch.GetTimestamp();
        Reports.Write(run, directory);
        return new()
        {
            ["run_s"] = ran,
            ["report_s"] = Stopwatch.GetElapsedTime(start).TotalSeconds,
            ["events"] = run.Results.Sum(row => row.Events.Count),
            ["record_bytes"] = new FileInfo(Path.Combine(directory, "run.json")).Length,
            ["report_bytes"] = new FileInfo(Path.Combine(directory, "report.html")).Length
        };
    }

    private static Dictionary<string, object> Read(string record)
    {
        long start = Stopwatch.GetTimestamp();
        var run = Run.Parse(File.ReadAllBytes(record));
        return new()
        {
            ["read_s"] = Stopwatch.GetElapsedTime(start).TotalSeconds,
            ["events"] = run.Results.Sum(row => row.Events.Count)
        };
    }

    private static readonly AsyncLocal<List<(int Attempt, int Rule)>> Pending = new();

    private sealed class Dense : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            // A treatment write records 18 events, a control write 2: 113 writes stay under the 2,028-event threshold at
            // which the engine stops admitting calls.
            List<(int Attempt, int Rule)> pending = [];
            Pending.Value = pending;
            await trial.Clock.SleepAsync(86_399_999, cancellationToken);
            for (int i = 0; i < 113; i++)
            {
                try
                {
                    await trial.WriteAsync(Post, _ => Task.FromResult(new Receipt<int>(1, true)), Agent);
                }
                catch (InjectedFault) { }
                foreach (var (attempt, rule) in pending) trial.Expose(attempt, rule, false);
                pending.Clear();
            }
            for (int i = 0; i < 2048 - 113 * (trial.Arm == "treatment" ? 18 : 2); i++) trial.Mark(new string('m', Long), Agent);
            for (int i = 0; i < 64; i++) trial.Observe(Most);
            return new Dictionary<string, int>(Scenario.Metrics) { ["reads"] = 1 };
        }
    }

    private sealed class Scenario : IScenario
    {
        internal static readonly Dictionary<string, int> Metrics = Enumerable.Range(0, 255)
            .ToDictionary(i => $"metric{i:000}".PadRight(Long, 'x'), _ => 1_000_000);

        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            string value = await trial.ReadAsync("lookup", _ => Task.FromResult("primary"), Agent);
            for (int i = 0; i < 2046; i++) trial.Mark(new string('m', Long), Agent);
            return new Dictionary<string, int>(Metrics) { ["reads"] = value is "primary" || value == new string('v', Long) ? 1 : 0 };
        }
    }
}
