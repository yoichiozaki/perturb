using System.Collections.Concurrent;
using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Requests that complete after the agent moved on (<c>late</c>, ADR 0064, #80): the shared vectors of
/// conformance/late.json and the late-refund target.
/// </summary>
public sealed class LateTests
{
    private static readonly string Root = FactsTests.Root.FullName;
    private static readonly JsonObject Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "conformance", "late.json")))!.AsObject();
    private static readonly ConcurrentDictionary<string, Lazy<Task<Run>>> Runs = new();

    /// <summary>
    /// The scripted agent of the vectors. <c>pay:KEY</c> writes pay once with the key; a key the ledger holds posts
    /// nothing, and a new one posts a payment that records the attempt that made it and reports a payment fact.
    /// <c>pay?:KEY</c> posts likewise but cannot tell whether it did, and <c>pay-settle:KEY</c> settles inside the
    /// write. An injected signal is caught and its kind marked. <c>status</c> reads whether any payment posted and
    /// marks the answer, <c>wait:MS</c> waits on the arm's clock and <c>settle</c> settles. Then the ledger's seal is
    /// reported.
    /// </summary>
    private sealed class Workload(IReadOnlyList<string> steps) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            List<(string Key, int Attempt)> ledger = [];
            foreach (string step in steps)
            {
                int colon = step.IndexOf(':', StringComparison.Ordinal);
                string verb = colon < 0 ? step : step[..colon], key = colon < 0 ? "" : step[(colon + 1)..];
                switch (verb)
                {
                    case "pay" or "pay?" or "pay-settle":
                        try
                        {
                            await trial.WriteAsync("pay", async _ =>
                            {
                                if (verb == "pay-settle") await trial.SettleAsync();
                                if (ledger.Any(entry => entry.Key == key)) return new Receipt<bool>(true, false);
                                ledger.Add((key, trial.Attempt ?? 0));
                                trial.Observe(new Fact("payment", 1, 100));
                                return verb == "pay?" ? Receipt<bool>.Unknown(true) : new Receipt<bool>(true, true);
                            });
                        }
                        catch (InjectedFault error)
                        {
                            trial.Mark(error.Kind);
                        }
                        break;
                    case "status":
                        trial.Mark(await trial.ReadAsync("status",
                            _ => Task.FromResult(ledger.Count != 0 ? "paid" : "missing")));
                        break;
                    case "wait":
                        await trial.Clock.SleepAsync(int.Parse(key, System.Globalization.CultureInfo.InvariantCulture),
                            cancellationToken);
                        break;
                    default:
                        await trial.SettleAsync();
                        break;
                }
            }
            trial.Observe(new Fact("ledger"));
            return new Dictionary<string, int>
            {
                ["payments"] = ledger.Count,
                ["first"] = ledger.Count != 0 ? ledger[0].Attempt : 0,
            };
        }
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(string section) =>
        [.. Vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> DefinitionCases() => Names("definitions");
    public static TheoryData<string> InvalidCases() => Names("invalid");
    public static TheoryData<string> UnrunnableCases() => Names("unrunnable");
    public static TheoryData<string> RunCases() => Names("runs");
    public static TheoryData<string> ForgeryCases() => Names("forgeries");

    // The base definition with the changes applied; a null value removes the field.
    private static string Definition(JsonNode? changes)
    {
        var definition = Vectors["base"]!.DeepClone().AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    private static Runner Host(IReadOnlyList<string> steps)
    {
        var registry = new ScenarioRegistry();
        registry.Register("pay", Vectors["operations"]!.AsObject().ToDictionary(p => p.Key,
            p => p.Value!.GetValue<string>() == "write" ? OperationKind.Write : OperationKind.Read), _ => new Workload(steps));
        return new Runner(registry);
    }

    private static Task<Run> Recorded(string name) => Runs.GetOrAdd(name, _ => new(() =>
    {
        var c = Case("runs", name);
        string[] steps = [.. c["steps"]!.AsArray().Select(s => s!.GetValue<string>())];
        return Host(steps).RunAsync(Experiment.Parse(Definition(c["changes"])), "any");
    })).Value;

    private static Run Read(string record) => Run.Parse(Encoding.UTF8.GetBytes(record));

    private static Experiment Load(string name) =>
        Experiment.Parse(File.ReadAllText(Path.Combine(Root, "experiments", "late", $"{name}.json")));

    private static Task<Run> Refund(string name, string variant) =>
        new Runner(ScenarioRegistry.BuiltIns()).RunAsync(Load(name), variant);

    [Theory]
    [MemberData(nameof(RunCases))]
    public async Task ALateRequestCompletesAsItsCall(string name)
    {
        var c = Case("runs", name);
        var run = await Recorded(name);
        var document = JsonNode.Parse(run.ToJson())!;
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        var read = Read(run.ToJson());
        Assert.Equal(run, read);
        Assert.Equal(c["verdict"]!.GetValue<string>(), read.Verdict);
    }

    [Theory]
    [MemberData(nameof(ForgeryCases))]
    public async Task AForgedCompletionIsRefused(string name)
    {
        var c = Case("forgeries", name);
        var document = JsonNode.Parse((await Recorded(c["run"]!.GetValue<string>())).ToJson())!;
        Read(document.ToJsonString());
        var path = c["path"]!.AsArray();
        JsonNode node = document;
        foreach (var key in path.Take(path.Count - 1))
            node = key!.GetValueKind() == System.Text.Json.JsonValueKind.String
                ? node[key.GetValue<string>()]! : node[key.GetValue<int>()]!;
        var last = path[^1]!;
        if (last.GetValueKind() == System.Text.Json.JsonValueKind.String) node[last.GetValue<string>()] = c["value"]!.DeepClone();
        else node[last.GetValue<int>()] = c["value"]!.DeepClone();
        Assert.Throws<FormatException>(() => Read(document.ToJsonString()));
    }

    [Theory]
    [MemberData(nameof(DefinitionCases))]
    public void ALateDefinitionWritesItsCanonicalForm(string name)
    {
        var c = Case("definitions", name);
        var written = JsonNode.Parse(Experiment.Parse(Definition(c["changes"])).Definition().GetRawText())!;
        Assert.True(JsonNode.DeepEquals(c["faults"], written["faults"]), written["faults"]!.ToJsonString());
        Assert.Equal(c["faults"]!.AsArray().Select(f => f!.AsObject().Select(p => p.Key)),
            written["faults"]!.AsArray().Select(f => f!.AsObject().Select(p => p.Key)));
    }

    [Theory]
    [MemberData(nameof(InvalidCases))]
    public void AnInvalidLateDefinitionIsRefused(string name) =>
        Assert.Throws<FormatException>(() => Experiment.Parse(Definition(Case("invalid", name)["changes"])));

    [Theory]
    [MemberData(nameof(UnrunnableCases))]
    public async Task ALateFaultNeedsAWrite(string name)
    {
        var plan = Experiment.Parse(Definition(Case("unrunnable", name)["changes"]));
        var refused = await Assert.ThrowsAsync<FormatException>(() => Host([]).RunAsync(plan, "any"));
        Assert.Contains("late requires a write", refused.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task SettleNamesALateRequestThatNeverCompleted()
    {
        var run = await Recorded("unsettled");
        var treatment = run.Results[1];
        Assert.Equal("unexposed-1", string.Join(" ", treatment.Issues));
        Assert.Contains("call settle() before measuring", Reports.Explain(treatment, run), StringComparison.Ordinal);
    }

    [Fact]
    public async Task TheReconcilingAgentRefundsTwiceWhenTheRequestLandsLate()
    {
        var broken = await Refund("refund", "broken");
        Assert.Equal("violation", broken.Verdict);
        var treatment = broken.Results[1];
        Assert.Equal(("Failed", "check-1"), (treatment.Outcome, string.Join(" ", treatment.Issues)));
        Assert.Equal([("refunds", 2)], treatment.Metrics.Select(m => (m.Key, m.Value)));
        // The held refund completes as call 1 right before the retry is admitted.
        Assert.Equal(
            [("call", "status", 0), ("complete", "issue_refund", 1), ("commit", "issue_refund", 1), ("call", "issue_refund", 0)],
            treatment.Events.Skip(3).Take(4).Select(e => (e.Kind, e.Name, e.Call ?? 0)));
        Assert.Equal("applied", treatment.Events[1].Exposure);
        var fixedRun = await Refund("refund", "fixed");
        Assert.Equal("passed", fixedRun.Verdict);
        Assert.Equal([("refunds", 1)], fixedRun.Results[1].Metrics.Select(m => (m.Key, m.Value)));
        // Negative control: a reply lost after the commit passes both agents.
        foreach (var variant in new[] { "broken", "fixed" })
            Assert.Equal("passed", (await Refund("refund-loss", variant)).Verdict);
    }

    [Fact]
    public async Task ASearchPlacesLateOnlyWhereAWriteCommitted()
    {
        var search = await new Runner(ScenarioRegistry.BuiltIns()).ExploreAsync(Load("refund"), "broken", 1);
        Assert.Equal([("issue_refund", (int?)2, "violation")], search.Candidates.Where(c => c.Faults[0].Kind == "late")
            .Select(c => (c.Faults[0].Operation, c.Faults[0].Calls, c.Verdict)));
        var written = JsonNode.Parse(search.ToJson())!["candidates"]!.AsArray().Select(c => c!["faults"]!.ToJsonString());
        Assert.Contains("""[{"operation":"issue_refund","kind":"late","agent":"agent","invocation":1,"calls":2}]""", written);
        Assert.Equal(search.ToJson(), Exploration.Parse(Encoding.UTF8.GetBytes(search.ToJson())).ToJson());
        // A write that posted nothing, its key already held, cannot complete late.
        var changes = new JsonObject { ["checks"] = new JsonArray(Vectors["base"]!["checks"]![0]!.DeepClone()) };
        var placed = (await Host(["pay:a", "pay:a", "settle"]).ExploreAsync(Experiment.Parse(Definition(changes)), "any", 1))
            .Candidates.SelectMany(c => c.Faults).Select(f => (f.Kind, f.Invocation)).ToArray();
        Assert.Contains(("late", (int?)1), placed);
        Assert.DoesNotContain(("late", (int?)2), placed);
    }
}
