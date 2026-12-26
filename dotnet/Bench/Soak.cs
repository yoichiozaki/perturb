using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb;

/// <summary>
/// The .NET counterpart of benchmarks/soak.py: runs the built-in simulations in one long-lived process and prints
/// memory, latency and leftover work once per window as JSON lines. conformance/soak.py applies the budgets.
/// </summary>
internal static class Soak
{
    public static async Task<int> RunAsync(double seconds, double window)
    {
        if (!(window > 0 && window <= seconds)) throw new ArgumentOutOfRangeException(nameof(window));
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plans = Directory.GetFiles("experiments", "*.json").Order(StringComparer.Ordinal)
            .Select(path => runner.Parse(File.ReadAllText(path))).ToArray();
        var expected = new Dictionary<(string, string), JsonNode>();
        string output = Directory.CreateTempSubdirectory("perturb-soak-").FullName;
        try
        {
            using var process = Process.GetCurrentProcess();
            var clock = Stopwatch.StartNew();
            var boundary = TimeSpan.FromSeconds(window);
            var end = TimeSpan.FromSeconds(seconds);
            var samples = new List<double>();
            int runs = 0, number = 0, iterations = 0;
            var cpu = process.TotalProcessorTime;
            while (true)
            {
                long tick = Stopwatch.GetTimestamp();
                var records = new Dictionary<string, Run>();
                foreach (var plan in plans)
                {
                    foreach (string variant in new[] { "broken", "fixed" })
                    {
                        var run = await runner.RunAsync(plan, variant);
                        var document = JsonNode.Parse(run.ToJson())!.AsObject();
                        // The manifest holds provenance, not evidence.
                        document.Remove("manifest");
                        if (!expected.TryAdd((plan.Name, variant), document)
                            && !JsonNode.DeepEquals(expected[(plan.Name, variant)], document))
                        {
                            Console.Error.WriteLine($"{plan.Name} {variant} changed after {iterations} iterations");
                            return 1;
                        }
                        records[variant] = run;
                        runs++;
                    }
                    if (plan == plans[iterations % plans.Length])
                    {
                        // The report path: compare, write every output, read the record back.
                        Reports.Write(records["fixed"], output, records["broken"]);
                        if (Run.Parse(File.ReadAllBytes(Path.Combine(output, "run.json"))).ToJson() != records["fixed"].ToJson())
                        {
                            Console.Error.WriteLine("A written record read back differently");
                            return 1;
                        }
                    }
                }
                samples.Add(Stopwatch.GetElapsedTime(tick).TotalMilliseconds);
                iterations++;
                var now = clock.Elapsed;
                if (now < boundary && now < end) continue;
                process.Refresh();
                // Timer waits dominate the wall time; processor time shows the work.
                double cpuMs = (process.TotalProcessorTime - cpu).TotalMilliseconds / samples.Count;
                long retained = GC.GetTotalMemory(forceFullCollection: true);
                samples.Sort();
                Console.WriteLine(JsonSerializer.Serialize(new
                {
                    runtime = System.Runtime.InteropServices.RuntimeInformation.FrameworkDescription,
                    window = ++number,
                    elapsed_s = Math.Round(now.TotalSeconds, 3),
                    iterations = samples.Count,
                    runs,
                    p50_ms = samples.Count % 2 == 1 ? samples[samples.Count / 2]
                        : (samples[samples.Count / 2 - 1] + samples[samples.Count / 2]) / 2,
                    p99_ms = samples[(samples.Count * 99 - 1) / 100],
                    max_ms = samples[^1],
                    cpu_ms = cpuMs,
                    // Managed heap after a full, compacting collection.
                    retained,
                    retained_unit = "bytes",
                    // Process counters that a platform does not support read as -1 (macOS reports 0 for the peak).
                    peak_resident_bytes = Counter(() => process.PeakWorkingSet64),
                    // Work left behind by finished runs: deadline timers that were never disposed.
                    timers = Timer.ActiveCount,
                    threads = Counter(() => process.Threads.Count),
                    handles = Counter(() => process.HandleCount)
                }));
                samples.Clear();
                runs = 0;
                if (now >= end) return 0;
                boundary = now + TimeSpan.FromSeconds(window);
                process.Refresh();
                cpu = process.TotalProcessorTime;
            }
        }
        finally
        {
            try { Directory.Delete(output, recursive: true); }
            catch (IOException) { }
        }
    }

    private static long Counter(Func<long> read)
    {
        try { return read(); }
        catch (Exception error) when (error is PlatformNotSupportedException or InvalidOperationException) { return -1; }
    }
}
