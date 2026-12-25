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
            "write" => await WriteAsync(path),
            "read" => Read(path),
            _ => throw new ArgumentException("Use large write DIR or large read RECORD.", nameof(mode))
        };
        using var process = Process.GetCurrentProcess();
        cost["limit_bytes"] = Run.ByteLimit;
        cost["peak_resident_bytes"] = process.PeakWorkingSet64;
        Console.WriteLine(JsonSerializer.Serialize(new Dictionary<string, object> { ["sdk"] = "dotnet" }.Concat(cost)
            .ToDictionary()));
        return 0;
    }

    private static async Task<Dictionary<string, object>> WriteAsync(string directory)
    {
        var registry = new ScenarioRegistry();
        registry.Register(new string('t', Long), new Dictionary<string, OperationKind> { ["lookup"] = OperationKind.Read },
            _ => new Scenario());
        var runner = new Runner(registry);
        // Mirrors PLAN in benchmarks/large.py.
        var plan = runner.Parse(JsonSerializer.Serialize(new Dictionary<string, object>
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
        run.AssertPassed();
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

    private sealed class Scenario : IScenario
    {
        private static readonly Dictionary<string, int> Metrics = Enumerable.Range(0, 255)
            .ToDictionary(i => $"metric{i:000}".PadRight(Long, 'x'), _ => 1_000_000);

        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            string value = await trial.ReadAsync("lookup", _ => Task.FromResult("primary"), Agent);
            for (int i = 0; i < 2046; i++) trial.Mark(new string('m', Long), Agent);
            return new Dictionary<string, int>(Metrics) { ["reads"] = value is "primary" || value == new string('v', Long) ? 1 : 0 };
        }
    }
}
