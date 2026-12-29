using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// A host defect that the scenario swallows still decides its arm (R-OUT-7), with the shared cases of
/// conformance/latched.json.
/// </summary>
public sealed class LatchedTests
{
    private static readonly JsonNode Vectors = Load();

    private static JsonNode Load()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "latched.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "latched.json")))!;
    }

    private static readonly Experiment Plan = Experiment.Parse(Vectors["definition"]!.ToJsonString());

    private static readonly IReadOnlyDictionary<string, int> Ok = new Dictionary<string, int> { ["ok"] = 1 };

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static async Task ProbeAsync(Trial t, JsonNode c)
    {
        string agent = c["agent"]?.GetValue<string>() ?? "agent";
        string name = c["label"]?.GetValue<string>() ?? "probe";
        switch (c["probe"]!.GetValue<string>())
        {
            case "read":
                await t.ReadAsync("look", _ => Task.FromResult("ok"), agent);
                break;
            case "write":
                await t.WriteAsync("post", _ => Task.FromResult(new Receipt<string>("posted", true)), agent);
                break;
            case "call":
                await t.CallAsync("ask", _ => Task.FromResult("ok"), agent);
                break;
            case "mark":
                t.Mark(name, agent);
                break;
            case "note":
                t.Note(name, agent);
                break;
        }
    }

    private static Runner Create(JsonNode c)
    {
        bool ended = c["ended"]?.GetValue<bool>() ?? false;
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind>
        {
            ["get"] = OperationKind.Read,
            ["look"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["ask"] = OperationKind.Call,
        }, experiment => new Lambda(async (t, cancellationToken) =>
        {
            if (!ended)
            {
                try { await ProbeAsync(t, c); }
                catch (Exception) { }
            }
            try
            {
                await t.ReadAsync("get", _ => Task.FromResult("ok"));
            }
            catch (InjectedFault) when (ended)
            {
                var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                _ = t.Fork(async ct =>
                {
                    try
                    {
                        started.SetResult();
                        await Task.Delay(Timeout.Infinite, ct);
                    }
                    catch (OperationCanceledException)
                    {
                        try { await ProbeAsync(t, c); }
                        catch (Exception) { }
                        throw;
                    }
                });
                await started.Task;
                throw;
            }
            catch (InjectedFault) { }
            return Ok;
        }));
        return new Runner(registry);
    }

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var c in Vectors["cases"]!.AsArray()) data.Add(c!["name"]!.GetValue<string>());
        return data;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task ASwallowedDefectDecidesItsArm(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(v => v!["name"]!.GetValue<string>() == name)!;
        var run = await Create(c).RunAsync(Plan);
        Assert.Equal(c["rows"]!.AsArray().Select(r => r!.GetValue<string>()), run.Results.Select(r => r.Outcome));
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        // The runtime's own reader accepts every record it writes.
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
    }
}
