using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Privacy of records, reports and summaries (#68, ADR 0050): the manifest refuses the credential forms of
/// conformance/manifest.json, and the synthetic markers of conformance/markers.json, planted in a tool argument, a
/// reply, an exception and a hypothesis, reach no file, path or summary.
/// </summary>
public sealed class PrivacyTests
{
    private static string Repository(params string[] parts)
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "manifest.json"))) dir = dir.Parent;
        return Path.Combine([dir!.FullName, .. parts]);
    }

    private static readonly JsonNode Vectors = JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "manifest.json")))!;

    private static readonly IReadOnlyDictionary<string, string> Markers =
        JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "markers.json")))!["markers"]!.AsObject()
            .ToDictionary(p => p.Key, p => p.Value!.GetValue<string>());

    // A value that the vectors state in pieces: a string, or [string, count].
    private static string Pieces(JsonNode? pieces) => string.Concat(pieces!.AsArray().Select(p =>
        p is JsonValue ? p.GetValue<string>() : string.Concat(Enumerable.Repeat(p![0]!.GetValue<string>(), p[1]!.GetValue<int>()))));

    public static TheoryData<int> Refused() => [.. Enumerable.Range(0, Vectors["refused"]!.AsArray().Count)];

    private sealed class Scenario(Func<Trial, CancellationToken, Task<int>> execute) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            new Dictionary<string, int> { ["charges"] = await execute(trial, cancellationToken) };

        public ValueTask DisposeAsync() => ValueTask.CompletedTask;
    }

    private static Runner Runner(Func<Trial, CancellationToken, Task<int>> execute,
        IReadOnlyDictionary<string, FaultHandler>? faults = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("markers", new Dictionary<string, OperationKind>
        {
            ["lookup"] = OperationKind.Read,
            ["charge"] = OperationKind.Write,
            ["notify"] = OperationKind.Call,
            ["audit"] = OperationKind.Call
        }, _ => new Scenario(execute));
        return new Runner(registry, faults);
    }

    private static Experiment Plan(Runner runner, string fault) => runner.Parse($$"""
        {"apiVersion":"perturb.dev/v1","name":"markers","target":"markers","trials":1,"seed":0,
         "hypothesis":"An order is charged once ({{Markers["hypothesis"]}}).","faults":[{{fault}}],
         "checks":[{"kind":"max","metric":"charges","limit":1}]}
        """);

    [Theory]
    [MemberData(nameof(Refused))]
    public async Task TheManifestRefusesEachCredentialForm(int index)
    {
        var vector = Vectors["refused"]![index]!;
        string key = vector["key"]!.GetValue<string>(), value = Pieces(vector["value"]);
        var runner = Runner((_, _) => Task.FromResult(0));
        var plan = Plan(runner, """{"kind":"fail","operation":"notify"}""");
        var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.RunAsync(plan, manifest: new Dictionary<string, string> { [key] = value }));
        Assert.Contains("looks like a credential", refused.Message, StringComparison.Ordinal);
        // The message names the key and never the value.
        Assert.Contains($"'{key}'", refused.Message, StringComparison.Ordinal);
        Assert.DoesNotContain(value, refused.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task TheManifestAcceptsEachNearMiss()
    {
        var runner = Runner((_, _) => Task.FromResult(0));
        var plan = Plan(runner, """{"kind":"fail","operation":"notify"}""");
        List<string> refused = [];
        foreach (var vector in Vectors["accepted"]!.AsArray())
        {
            try
            {
                var entry = new Dictionary<string, string> { [vector!["key"]!.GetValue<string>()] = Pieces(vector["value"]) };
                var run = await runner.RunAsync(plan, manifest: entry);
                Assert.Equal(entry.Single().Value, run.Manifest[entry.Single().Key]);
            }
            catch (ArgumentException)
            {
                refused.Add(vector!["why"]!.GetValue<string>());
            }
        }
        Assert.Empty(refused);
    }

    // Looks an order up with a private argument, reads a private reply and charges again when a charge seems to fail.
    private static async Task<int> Retrying(Trial trial, CancellationToken token)
    {
        List<string> charges = [];
        string argument = Markers["argument"];
        string reply = await trial.ReadAsync("lookup", _ => Task.FromResult($"{Markers["reply"]} for {argument}"));
        for (int attempt = 0; attempt < 2; attempt++)
        {
            try
            {
                await trial.WriteAsync("charge", _ =>
                {
                    charges.Add(argument);
                    return Task.FromResult(new Receipt<string>(reply, true));
                });
                break;
            }
            catch (InjectedFault) { }
        }
        return charges.Count;
    }

    private static string Summary(Run run)
    {
        var failed = Assert.Throws<InvalidOperationException>(run.AssertPassed);
        return failed.Message;
    }

    // Each marker in a path, a file or a summary; a finding-N.json keeps the hypothesis by contract.
    private static List<string> Scan(string directory, IReadOnlyList<string> summaries)
    {
        List<string> found = [];
        foreach (var path in Directory.EnumerateFileSystemEntries(directory, "*", SearchOption.AllDirectories))
        {
            string where = Path.GetRelativePath(directory, path);
            foreach (var (marker, text) in Markers)
                if (where.Contains(text, StringComparison.Ordinal)) found.Add($"{marker} in the path {where}");
            if (!File.Exists(path)) continue;
            string content = File.ReadAllText(path);
            foreach (var (marker, text) in Markers)
            {
                bool keeps = Path.GetFileName(path).StartsWith("finding-", StringComparison.Ordinal) && marker == "hypothesis";
                if (content.Contains(text, StringComparison.Ordinal) && !keeps) found.Add($"{marker} in {where}");
            }
        }
        for (int n = 0; n < summaries.Count; n++)
            foreach (var (marker, text) in Markers)
                if (summaries[n].Contains(text, StringComparison.Ordinal)) found.Add($"{marker} in summary {n + 1}");
        return found;
    }

    [Fact]
    public async Task NoMarkerReachesAFileAPathOrASummary()
    {
        string directory = Path.Combine(Path.GetTempPath(), $"perturb-markers-{Guid.NewGuid():N}");
        try
        {
            List<string> summaries = [];
            var retrying = Runner(Retrying);
            var retried = await retrying.RunAsync(Plan(retrying, """{"kind":"response_loss","operation":"charge"}"""));
            Reports.Write(retried, Path.Combine(directory, "retried"));
            summaries.Add(Summary(retried));
            var raising = Runner(async (trial, _) =>
            {
                try { await trial.CallAsync("notify", _ => Task.FromResult(0)); }
                catch (InjectedFault) { throw new InvalidOperationException($"cannot notify: {Markers["exception"]}"); }
                return 0;
            });
            var handled = Runner(Retrying, new Dictionary<string, FaultHandler>
            {
                ["leak"] = (_, _) => throw new KeyNotFoundException(Markers["exception"])
            });
            var replaced = Runner(async (trial, _) =>
            {
                await trial.ReadAsync<string>("lookup", _ => Task.FromResult(Markers["reply"]),
                    _ => throw new ArgumentOutOfRangeException(null, Markers["exception"]));
                return 0;
            });
            var defective = Runner(async (trial, _) =>
            {
                var port = new Port(trial);
                try { await port.CallAsync("audit", _ => Task.FromResult(0)); }
                catch (InjectedFault) { throw port.Defect(new FormatException(Markers["exception"])); }
                return 0;
            });
            foreach (var (name, runner, fault, type) in new[]
            {
                ("raised", raising, """{"kind":"fail","operation":"notify"}""", "InvalidOperationException"),
                ("handled", handled, """{"kind":"leak","operation":"lookup"}""", "KeyNotFoundException"),
                ("replaced", replaced, """{"kind":"replace","operation":"lookup","value":"stale"}""",
                    "ArgumentOutOfRangeException"),
                ("defect", defective, """{"kind":"fail","operation":"audit"}""", "FormatException")
            })
            {
                var run = await runner.RunAsync(Plan(runner, fault));
                Assert.Equal("Infrastructure Error", run.Results[^1].Outcome);
                Reports.Write(run, Path.Combine(directory, name));
                string text = Summary(run);
                // The summary still names the exception's type.
                Assert.Contains($"caused by {type} (message not shown; read the row's error)", text, StringComparison.Ordinal);
                summaries.Add(text);
            }
            var explored = await retrying.ExploreAsync(Plan(retrying, """{"kind":"response_loss","operation":"charge"}"""));
            Assert.NotEmpty(explored.Findings);
            Reports.WriteExploration(explored, Path.Combine(directory, "explored"));
            Assert.Empty(Scan(directory, summaries));
        }
        finally
        {
            if (Directory.Exists(directory)) Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public async Task ASummaryPrintsOnlyTheMessagesTheCoreWrote()
    {
        var unhandled = Runner(async (trial, _) =>
        {
            await trial.WriteAsync("charge", _ => Task.FromResult(new Receipt<int>(1, true)));
            return 0;
        });
        var run = await unhandled.RunAsync(Plan(unhandled, """{"kind":"fail","operation":"charge"}"""));
        Assert.Contains("caused by InjectedFault: Injected fault.", Summary(run), StringComparison.Ordinal);
        var unregistered = Runner(async (trial, _) =>
        {
            // A framework swallows the error; the latched defect still ends the arm.
            try { await trial.ReadAsync("unknown", _ => Task.FromResult("x")); }
            catch (InvalidOperationException) { }
            return 0;
        });
        run = await unregistered.RunAsync(Plan(unregistered, """{"kind":"fail","operation":"charge"}"""));
        Assert.Contains("caused by InvalidOperationException: Operation 'unknown' is not registered", Summary(run),
            StringComparison.Ordinal);
        var metric = Runner((_, _) => Task.FromResult(2_000_000));
        run = await metric.RunAsync(Plan(metric, """{"kind":"fail","operation":"charge"}"""));
        Assert.Contains("caused by InvalidOperationException: Metric 'charges' must be an integer from 0 to 1000000.",
            Summary(run), StringComparison.Ordinal);
    }
}
