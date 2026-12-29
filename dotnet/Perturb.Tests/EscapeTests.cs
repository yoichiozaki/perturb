using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// An exception that leaves the scenario decides its arm by the signal's identity (R-OUT-6, R-OUT-7), with the shared
/// cases of conformance/escapes.json.
/// </summary>
public sealed class EscapeTests
{
    private static readonly JsonNode Vectors = Load();

    private static JsonNode Load()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "escapes.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "escapes.json")))!;
    }

    private static Experiment Plan(int? trials = null)
    {
        var definition = Vectors["definition"]!.DeepClone().AsObject();
        if (trials is { } count) definition["trials"] = count;
        return Experiment.Parse(definition.ToJsonString());
    }

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static readonly IReadOnlyDictionary<string, int> Ok = new Dictionary<string, int> { ["ok"] = 1 };

    private static Runner Create(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            _ => new Lambda(body));
        return new Runner(registry);
    }

    // A signal that an earlier run raised and the host kept.
    private static async Task<InjectedFault> StaleAsync()
    {
        List<InjectedFault> kept = [];
        await Create(async (t, _) =>
        {
            try
            {
                await t.ReadAsync("get", _ => Task.FromResult("ok"));
            }
            catch (InjectedFault signal)
            {
                kept.Add(signal);
            }
            return Ok;
        }).RunAsync(Plan());
        return kept[0];
    }

    private static Exception Build(JsonNode shape, InjectedFault signal, InjectedFault stale) => shape switch
    {
        JsonObject group => new AggregateException("members",
            group["group"]!.AsArray().Select(s => Build(s!, signal, stale))),
        _ => shape.GetValue<string>() switch
        {
            "signal" => signal,
            "stale" => stale,
            "error" => new KeyNotFoundException("the host's own error"),
            // The runtime's cancellation, which no caller requested.
            "cancel" => new OperationCanceledException(),
            var other => throw new ArgumentException($"unknown shape {other}"),
        },
    };

    private static async Task<Runner> EscapingAsync(JsonNode shape)
    {
        var stale = await StaleAsync();
        return Create(async (t, _) =>
        {
            try
            {
                await t.ReadAsync("get", _ => Task.FromResult("ok"));
            }
            catch (InjectedFault signal)
            {
                throw Build(shape, signal, stale);
            }
            return Ok;
        });
    }

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var c in Vectors["cases"]!.AsArray())
            if (c!["skip"]?["dotnet"] is null) data.Add(c["name"]!.GetValue<string>());
        return data;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task AnEscapedExceptionDecidesItsArm(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(v => v!["name"]!.GetValue<string>() == name)!;
        var run = await (await EscapingAsync(c["raise"]!)).RunAsync(Plan());
        Assert.Equal(c["rows"]!.GetValue<int>(), run.Results.Count);
        var treatment = run.Results[1];
        Assert.Equal(c["outcome"]!.GetValue<string>(), treatment.Outcome);
        Assert.Equal(c["issues"]!.AsArray().Select(i => i!.GetValue<string>()), treatment.Issues);
        Assert.NotNull(treatment.Error);
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        // The runtime's own reader accepts every record it writes.
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
    }

    [Fact]
    public async Task ACancellationInsideTheScenarioDoesNotEndAnExploration()
    {
        // One trial: with two, the baseline's own treatment would end it (#54).
        var found = await (await EscapingAsync(JsonValue.Create("cancel"))).ExploreAsync(Plan(trials: 1), depth: 1);
        Assert.Equal("passed", found.Control);
        Assert.Equal(["Passed", "Infrastructure Error"], found.Candidates[0].Evidence.Select(r => r.Outcome));
    }

    [Fact]
    public async Task AFailingScenarioKeepsItsOwnExceptionWhenItsWorkIsUnjoined()
    {
        var run = await Create((t, token) =>
        {
            _ = t.Fork(ct => Task.Delay(1000, ct));
            throw new KeyNotFoundException("the real cause");
        }).RunAsync(Plan());
        var control = run.Results[0];
        Assert.Equal("Infrastructure Error", control.Outcome);
        var error = Assert.IsType<KeyNotFoundException>(control.Error);
        Assert.Equal("Await successful trial children before returning.", error.Data["Perturb"]);
    }
}
