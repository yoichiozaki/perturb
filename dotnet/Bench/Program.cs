using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;
using Perturb;

if (args is ["soak", var seconds, var window])
    return await Soak.RunAsync(double.Parse(seconds, CultureInfo.InvariantCulture), double.Parse(window, CultureInfo.InvariantCulture));
if (args is ["large", var stage, var location]) return await Large.RunAsync(stage, location);
int iterations = args.Length == 0 ? 10000 : int.Parse(args[0]);
if (iterations is < 1 or > 1_000_000) throw new ArgumentOutOfRangeException(nameof(iterations));
var registry = new ScenarioRegistry();
registry.Register("probe", new Dictionary<string, OperationKind> { ["lookup"] = OperationKind.Read }, _ => new Probe());
var runner = new Runner(registry);
var observe = Plan(0);
var inject = Plan(10000);
using var process = Process.GetCurrentProcess();
Console.WriteLine(JsonSerializer.Serialize(new
{
    runtime = RuntimeInformation.FrameworkDescription,
    iterations,
    unit = "pair (two arms, one read each); no parsing, reporting or simulated delays"
}));
await Measure("bare", async () =>
{
    for (int i = 0; i < 2; i++) await Probe.Lookup(CancellationToken.None);
});
await Measure("disabled", async () =>
{
    for (int i = 0; i < 2; i++) await Probe.Read(null, CancellationToken.None);
});
await Measure("observe", () => RunPair(observe, "Not Exercised"));
await Measure("inject", () => RunPair(inject, "Passed"));
// The cost per pair once a run's fixed setup (validation, provenance) is shared by 100 trials.
foreach (var (mode, chance) in new[] { ("observe", 0), ("inject", 10000) })
{
    var plan = Plan(chance, trials: 100);
    for (int i = 0; i < 10; i++) await runner.RunAsync(plan);
    long begin = Stopwatch.GetTimestamp();
    for (int i = 0; i < 100; i++) await runner.RunAsync(plan);
    Console.WriteLine(JsonSerializer.Serialize(new
    {
        mode,
        trials_per_run = 100,
        runs = 100,
        mean_us_per_pair = Stopwatch.GetElapsedTime(begin).TotalMicroseconds / 10000
    }));
}
var load = new ScenarioRegistry();
load.Register("probe", new Dictionary<string, OperationKind> { ["lookup"] = OperationKind.Read }, _ => new LargeTrace());
var concurrent = new Runner(load);
var watch = Stopwatch.StartNew();
await Task.WhenAll(Enumerable.Range(0, 8).Select(async _ =>
{
    for (int index = 0; index < 25; index++)
    {
        var run = await concurrent.RunAsync(inject);
        run.AssertPassed();
        if (run.Results[1].Events.Count != 1802) throw new InvalidOperationException("Incomplete trace.");
    }
}));
Console.WriteLine(JsonSerializer.Serialize(new { pairs = 200, events = 720600, concurrency = 8, elapsed_s = watch.Elapsed.TotalSeconds }));
return 0;

Experiment Plan(int chance, int trials = 1) => runner.Parse($$"""
    {"apiVersion":"perturb.dev/v1","name":"latency","target":"probe",
     "hypothesis":"Reads complete.","seed":0,"trials":{{trials}},
     "faults":[{"operation":"lookup","kind":"replace","value":"alternate","chance":{{chance}}}],
     "checks":[{"kind":"min","metric":"reads","limit":1}]}
    """);

async Task RunPair(Experiment plan, string expected)
{
    var run = await runner.RunAsync(plan);
    if (run.Results.Count != 2 || run.Results[1].Outcome != expected)
        throw new InvalidOperationException("Unexpected benchmark outcome.");
}

async Task Measure(string mode, Func<Task> pair)
{
    for (int i = 0; i < 1000; i++) await pair();
    var samples = new long[iterations];
    GC.Collect();
    GC.WaitForPendingFinalizers();
    process.Refresh();
    long residentBefore = process.WorkingSet64;
    var cpu = process.TotalProcessorTime;
    long allocated = GC.GetTotalAllocatedBytes(true);
    long start = Stopwatch.GetTimestamp();
    for (int i = 0; i < samples.Length; i++)
    {
        long tick = Stopwatch.GetTimestamp();
        await pair();
        samples[i] = Stopwatch.GetTimestamp() - tick;
    }
    var elapsed = Stopwatch.GetElapsedTime(start);
    allocated = GC.GetTotalAllocatedBytes(true) - allocated;
    process.Refresh();
    cpu = process.TotalProcessorTime - cpu;
    Array.Sort(samples);
    double Percentile(int p) => samples[(iterations * p - 1) / 100] * 1e6 / Stopwatch.Frequency;
    Console.WriteLine(JsonSerializer.Serialize(new
    {
        mode,
        p50_us = Percentile(50),
        p95_us = Percentile(95),
        p99_us = Percentile(99),
        wall_ms = elapsed.TotalMilliseconds,
        cpu_ms = cpu.TotalMilliseconds,
        resident_before_bytes = residentBefore,
        resident_after_bytes = process.WorkingSet64,
        allocated_bytes_per_pair = (double)allocated / iterations
    }));
}

internal sealed class LargeTrace : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        for (int i = 0; i < 1800; i++) trial.Mark("sample");
        await Task.Yield();
        return await new Probe().ExecuteAsync(trial, cancellationToken);
    }
}

internal sealed class Probe : IScenario
{
    public static Task<string> Lookup(CancellationToken token) => Task.FromResult("primary");

    public static Task<string> Read(Trial? trial, CancellationToken token) =>
        trial == null ? Lookup(token) : trial.ReadAsync("lookup", Lookup);

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var value = await Read(trial, cancellationToken);
        return new Dictionary<string, int> { ["reads"] = value is "primary" or "alternate" ? 1 : 0 };
    }
}
