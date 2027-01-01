using System.Collections.Concurrent;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Redelivery and same-site placement (ADR 0066, #82): the shared vectors of conformance/redeliver.json and
/// conformance/explore-same-site.json, and the delivery target.
/// </summary>
public sealed class RedeliverTests
{
    private static readonly string Root = FactsTests.Root.FullName;
    private static readonly JsonObject Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "conformance", "redeliver.json")))!.AsObject();
    private static readonly JsonObject Sites =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "conformance", "explore-same-site.json")))!.AsObject();
    private static readonly ConcurrentDictionary<string, Lazy<Task<Run>>> Runs = new();
    private static readonly ConcurrentDictionary<string, Lazy<Task<Exploration>>> Searches = new();

    private sealed class Refused() : Exception("refused");

    /// <summary>
    /// The scripted agent of the vectors: each step writes pay with a key, or reads status. <c>pay</c> posts a key the
    /// ledger does not hold, <c>post</c> always posts and <c>post?</c> returns an unknown receipt; on a key the ledger
    /// holds <c>post!</c> raises and <c>post~</c> returns a malformed receipt, <c>post2</c> does not commit its first
    /// delivery and posts after, and <c>fail</c> always raises.
    /// </summary>
    private sealed class Workload(IReadOnlyList<string> steps) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            List<string> ledger = [];
            HashSet<string> tried = new(StringComparer.Ordinal);
            int deliveries = 0;

            Func<CancellationToken, Task<Receipt<bool>>> Pay(string key, string verb) => _ =>
            {
                deliveries++;
                bool held = ledger.Contains(key);
                if (verb == "post2" && tried.Add(key)) return Task.FromResult(new Receipt<bool>(false, false));
                if (verb == "fail" || (held && verb == "post!")) return Task.FromException<Receipt<bool>>(new Refused());
                // A receipt that is both committed and unknown is the C# form of a malformed one.
                if (held && verb == "post~") return Task.FromResult(new Receipt<bool>(true, true) { IsUnknown = true });
                if (held && verb == "pay") return Task.FromResult(new Receipt<bool>(true, false));
                ledger.Add(key);
                return Task.FromResult(verb == "post?" ? Receipt<bool>.Unknown(true) : new Receipt<bool>(true, true));
            };

            foreach (string step in steps)
            {
                int colon = step.IndexOf(':', StringComparison.Ordinal);
                string verb = colon < 0 ? step : step[..colon], key = colon < 0 ? "" : step[(colon + 1)..];
                if (verb == "status")
                {
                    trial.Mark(await trial.ReadAsync("status",
                        _ => Task.FromResult(ledger.Count != 0 ? "paid" : "missing")));
                    continue;
                }
                try
                {
                    await trial.WriteAsync("pay", Pay(key, verb));
                    trial.Mark("done");
                }
                catch (InjectedFault error)
                {
                    trial.Mark(error.Kind);
                }
                catch (Refused)
                {
                    trial.Mark("error");
                }
            }
            return new Dictionary<string, int> { ["payments"] = ledger.Count, ["deliveries"] = deliveries };
        }
    }

    private sealed class Body(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial);
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(JsonObject vectors, string section) =>
        [.. vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> RunCases() => Names(Vectors, "runs");
    public static TheoryData<string> ForgeryCases() => Names(Vectors, "forgeries");
    public static TheoryData<string> DefinitionCases() => Names(Vectors, "definitions");
    public static TheoryData<string> InvalidCases() => Names(Vectors, "invalid");
    public static TheoryData<string> UnrunnableCases() => Names(Vectors, "unrunnable");
    public static TheoryData<string> SiteCases() => Names(Sites, "cases");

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

    private static Runner Host(IScenario scenario, IReadOnlyDictionary<string, FaultHandler>? faults = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("pay", Vectors["operations"]!.AsObject().ToDictionary(p => p.Key,
            p => p.Value!.GetValue<string>() == "write" ? OperationKind.Write : OperationKind.Read), _ => scenario);
        return new Runner(registry, faults);
    }

    private static Task<Run> Recorded(string name) => Runs.GetOrAdd(name, _ => new(() =>
    {
        var c = Case("runs", name);
        string[] steps = [.. c["steps"]!.AsArray().Select(s => s!.GetValue<string>())];
        return Host(new Workload(steps)).RunAsync(Experiment.Parse(Definition(c["changes"])), "any");
    })).Value;

    private static Run Read(string record) => Run.Parse(Encoding.UTF8.GetBytes(record));

    // Set each edit's value at its path, or remove what the path names.
    private static JsonNode Edit(JsonNode document, JsonArray edits)
    {
        foreach (var edit in edits)
        {
            var path = edit!["path"]!.AsArray();
            var node = document;
            foreach (var key in path.Take(path.Count - 1))
                node = key!.GetValueKind() == JsonValueKind.Number ? node[key.GetValue<int>()]! : node[key.GetValue<string>()]!;
            var last = path[^1]!;
            bool index = last.GetValueKind() == JsonValueKind.Number;
            if (edit["remove"]?.GetValue<bool>() == true)
            {
                if (index) node.AsArray().RemoveAt(last.GetValue<int>());
                else node.AsObject().Remove(last.GetValue<string>());
            }
            else if (index) node[last.GetValue<int>()] = edit["value"]?.DeepClone();
            else node[last.GetValue<string>()] = edit["value"]?.DeepClone();
        }
        return document;
    }

    [Theory]
    [MemberData(nameof(RunCases))]
    public async Task ARedeliveredWriteIsRecordedAsTwoDeliveries(string name)
    {
        var c = Case("runs", name);
        var run = await Recorded(name);
        var document = JsonNode.Parse(run.ToJson())!;
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        var read = Read(run.ToJson());
        Assert.Equal(c["verdict"]!.GetValue<string>(), read.Verdict);
    }

    [Theory]
    [MemberData(nameof(ForgeryCases))]
    public async Task AForgedRedeliveryIsRefused(string name)
    {
        var c = Case("forgeries", name);
        var document = JsonNode.Parse((await Recorded(c["run"]!.GetValue<string>())).ToJson())!;
        Read(document.ToJsonString());
        Edit(document, c["edits"]!.AsArray());
        Assert.Throws<FormatException>(() => Read(document.ToJsonString()));
    }

    [Theory]
    [MemberData(nameof(DefinitionCases))]
    public void ARedeliverDefinitionWritesItsCanonicalForm(string name)
    {
        var c = Case("definitions", name);
        var written = JsonNode.Parse(Experiment.Parse(Definition(c["changes"])).Definition().GetRawText())!;
        Assert.True(JsonNode.DeepEquals(c["faults"], written["faults"]), written["faults"]!.ToJsonString());
        Assert.Equal(c["faults"]!.AsArray().Select(f => f!.AsObject().Select(p => p.Key)),
            written["faults"]!.AsArray().Select(f => f!.AsObject().Select(p => p.Key)));
    }

    [Theory]
    [MemberData(nameof(InvalidCases))]
    public void AnInvalidRedeliverDefinitionIsRefused(string name) =>
        Assert.Throws<FormatException>(() => Experiment.Parse(Definition(Case("invalid", name)["changes"])));

    [Theory]
    [MemberData(nameof(UnrunnableCases))]
    public void ARedeliverRuleBindsToOneWrite(string name)
    {
        var c = Case("unrunnable", name);
        var plan = Experiment.Parse(Definition(c["changes"]));
        // A host cannot register a handler for a built-in kind: the Runner refuses it as it is made.
        if (c["custom"] is { } custom)
        {
            Assert.Throws<ArgumentException>(() => Host(new Workload([]), new Dictionary<string, FaultHandler>
            {
                [custom.GetValue<string>()] = (_, _) => ValueTask.FromResult(FaultEffect.Continue)
            }));
            return;
        }
        Assert.Throws<FormatException>(() => Host(new Workload([])).Validate(plan));
    }

    [Fact]
    public void ADispatchKindAfterARedeliveryIsRefusedAndBeforeItIsNot()
    {
        // The redelivery runs the action twice after the call's dispatch effects: a later dispatch rule on the call
        // could act after it, so it is refused.
        FaultHandler reorder = (_, _) => ValueTask.FromResult(FaultEffect.Continue);
        var dispatch = new Dictionary<string, FaultHandler> { ["reorder"] = FaultPhases.Phased(FaultPhase.Dispatch, reorder) };
        HashSet<string> custom = ["reorder"];
        var plan = Experiment.Parse(Definition(JsonNode.Parse("""
            {"faults": [{"kind": "redeliver", "operation": "pay"}, {"kind": "reorder", "operation": "pay"}]}
            """)), custom);
        var refused = Assert.Throws<FormatException>(() => Host(new Workload([]), dispatch).Validate(plan));
        Assert.Contains("dispatch phase", refused.Message, StringComparison.Ordinal);
        // A custom dispatch rule before it keeps the phase open as well.
        var first = Experiment.Parse(Definition(JsonNode.Parse("""
            {"faults": [{"kind": "reorder", "operation": "pay"}, {"kind": "redeliver", "operation": "pay"}]}
            """)), custom);
        refused = Assert.Throws<FormatException>(() => Host(new Workload([]), dispatch).Validate(first));
        Assert.Contains("dispatch phase", refused.Message, StringComparison.Ordinal);
        // Negative control: an admit kind after it acts before the deliveries.
        Host(new Workload([]), new Dictionary<string, FaultHandler> { ["reorder"] = reorder }).Validate(plan);
    }

    private static Task<Run> Delivery(string name, string variant, JsonNode? faults = null)
    {
        var raw = JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "experiments", "delivery", $"{name}.json")))!;
        if (faults is not null) raw["faults"] = faults;
        var hosted = ScenarioRegistry.Kinds("delivery");
        var plan = Experiment.Parse(raw.ToJsonString(), hosted.Keys.ToHashSet(StringComparer.Ordinal));
        return new Runner(ScenarioRegistry.BuiltIns(), hosted).RunAsync(plan, variant);
    }

    [Fact]
    public async Task TheKeyLostOnARedeliveredRefundPostsItTwice()
    {
        var broken = await Delivery("refund", "broken");
        Assert.Equal("violation", broken.Verdict);
        var treatment = broken.Results[1];
        Assert.Equal("Failed", treatment.Outcome);
        Assert.Equal([("refunds", 2)], treatment.Metrics.Select(m => (m.Key, m.Value)));
        Assert.Equal(
            [("call", "send_refund", null), ("inject", "lost_key", "applied"), ("inject", "redeliver", "applied"),
                ("commit", "send_refund", null), ("commit", "send_refund", (string?)null)],
            treatment.Events.Take(5).Select(e => (e.Kind, e.Name, e.Exposure)));
        var fixedRun = await Delivery("refund", "fixed");
        Assert.Equal("passed", fixedRun.Verdict);
        Assert.Equal([("refunds", 1)], fixedRun.Results[1].Metrics.Select(m => (m.Key, m.Value)));
        // Negative controls: each fault alone posts one refund through both consumers.
        foreach (string fault in new[] { "lost_key", "redeliver" })
            foreach (string variant in new[] { "broken", "fixed" })
            {
                var alone = await Delivery("refund", variant,
                    new JsonArray(new JsonObject { ["kind"] = fault, ["operation"] = "send_refund" }));
                Assert.True(alone.Verdict == "passed", $"{fault} {variant}");
                Assert.Equal([("refunds", 1)], alone.Results[1].Metrics.Select(m => (m.Key, m.Value)));
            }
    }

    [Fact]
    public async Task TheLostKeyHandlerNeedsTheDeliveryTarget()
    {
        var plan = Experiment.Parse(Definition(JsonNode.Parse("""{"faults": [{"kind": "lost_key", "operation": "pay"}]}""")),
            new HashSet<string> { "lost_key" });
        var run = await Host(new Workload(["post:a"]), ScenarioRegistry.Kinds("delivery")).RunAsync(plan, "any");
        Assert.Equal("Infrastructure Error", run.Results[1].Outcome);
    }

    private static Task<Exploration> Search(string name) => Searches.GetOrAdd(name, _ => new(() =>
    {
        var settings = Sites["searches"]![name]!;
        var raw = JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, settings["definition"]!.GetValue<string>())))!;
        if (settings["faults"] is { } faults) raw["faults"] = faults.DeepClone();
        var runner = new Runner(ScenarioRegistry.BuiltIns(), ScenarioRegistry.Kinds(raw["target"]!.GetValue<string>()));
        return runner.ExploreAsync(runner.Parse(raw.ToJsonString()), settings["variant"]!.GetValue<string>(),
            settings["depth"]!.GetValue<int>(), settings["budget"]!.GetValue<int>());
    })).Value;

    [Theory]
    [MemberData(nameof(SiteCases))]
    public async Task SameSiteVectors(string name)
    {
        var c = Sites["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!;
        var searched = await Search(c["search"]!.GetValue<string>());
        var document = Edit(JsonNode.Parse(searched.ToJson())!, c["edits"]!.AsArray());
        Exploration found;
        // Only a v3 exploration can be read back and verified.
        if (document["apiVersion"]!.GetValue<string>() == Experiment.V3)
        {
            try
            {
                found = Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString()));
            }
            catch (FormatException error)
            {
                Assert.True(c["accepted"] is null, $"refused {name}: {error.Message}");
                return;
            }
            Assert.True(JsonNode.DeepEquals(document, JsonNode.Parse(found.ToJson())));
        }
        else found = searched;
        Assert.True(c["accepted"] is JsonObject, $"accepted the forgery {name}");
        var expected = c["accepted"]!;
        Assert.Equal(expected["verdict"]!.GetValue<string>(), found.Verdict);
        Assert.Equal(expected["candidates"]!.GetValue<int>(), document["candidates"]!.AsArray().Count);
        var findings = new JsonArray([.. document["candidates"]!.AsArray()
            .Where(d => d!["verdict"]!.GetValue<string>() == "violation")
            .Select(d => (JsonNode)new JsonArray([.. d!["faults"]!.AsArray().Select(f => (JsonNode)new JsonArray(
                f!["kind"]!.DeepClone(), f["operation"]!.DeepClone(), f["invocation"]!.DeepClone()))]))]);
        Assert.True(JsonNode.DeepEquals(expected["findings"], findings), findings.ToJsonString());
        if (expected["calls"] is { } calls)
        {
            var listed = new JsonArray([.. document["boundary"]!["calls"]!.AsArray().Select(s => (JsonNode)new JsonArray(
                s!["after"]!.DeepClone(), s["operation"]!.DeepClone(), s["agent"]!.DeepClone(),
                s["invocation"]!.DeepClone(), s["phase"]?.DeepClone()))]);
            Assert.True(JsonNode.DeepEquals(calls, listed), listed.ToJsonString());
        }
        else Assert.Null(document["boundary"]);
    }

    [Fact]
    public async Task ALostKeyAfterARedeliveryIsNotPlaced()
    {
        // The redelivery acts in dispatch, after the admit phase where lost_key acts: the search does not put lost_key
        // on the call it redelivered.
        var found = await Search("broken");
        var pairs = found.Candidates.Where(c => c.Faults.Count == 2).Select(c => (c.Faults[0].Kind, c.Faults[1].Kind))
            .ToArray();
        Assert.Contains(("lost_key", "redeliver"), pairs);
        Assert.DoesNotContain(("redeliver", "lost_key"), pairs);
        Assert.Contains(("redeliver", "response_loss"), pairs);
    }

    [Fact]
    public async Task APhasedKindKeepsItsPhaseAtTheSameSite()
    {
        // A response kind that continues leaves only acknowledge (response_loss) to its call; a v1 search places
        // nothing at the same call.
        AsyncLocal<Dictionary<int, int>?> rewritten = new();
        var scenario = new Body(async trial =>
        {
            Dictionary<int, int> noted = [];
            rewritten.Value = noted;
            try
            {
                await trial.WriteAsync("pay", _ =>
                {
                    int attempt = trial.Attempt ?? 0;
                    if (noted.Remove(attempt, out int rule)) trial.Expose(attempt, rule, true);
                    return Task.FromResult(new Receipt<bool>(true, true));
                });
            }
            catch (InjectedFault) { }
            return new Dictionary<string, int> { ["payments"] = 1 };
        });
        FaultHandler rewrite = (context, _) =>
        {
            rewritten.Value![context.Attempt] = context.Rule;
            return ValueTask.FromResult(FaultEffect.Continue);
        };

        Task<Exploration> Explore(string version)
        {
            var registry = new ScenarioRegistry();
            registry.Register("pay", new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Write }, _ => scenario);
            var runner = new Runner(registry, new Dictionary<string, FaultHandler>
            {
                ["rewrite"] = FaultPhases.Phased(FaultPhase.Response, rewrite)
            });
            string definition = Definition(JsonNode.Parse("""
                {"faults": [{"kind": "rewrite", "operation": "pay"}],
                 "checks": [{"kind": "max", "metric": "payments", "limit": 1}]}
                """));
            return runner.ExploreAsync(runner.Parse(Contracts.Under(version, definition)), "any");
        }

        var found = await Explore(Experiment.V3);
        Assert.NotNull(found.Boundary);
        Assert.Equal([(4, FaultPhase.Response)],
            found.Boundary.Calls.Where(c => c.Phase is not null).Select(c => (c.After, c.Phase!.Value)));
        Assert.Contains(("rewrite", "response_loss"),
            found.Candidates.Where(c => c.Faults.Count == 2).Select(c => (c.Faults[0].Kind, c.Faults[1].Kind)));
        var legacy = await Explore(Experiment.Version);
        Assert.All(legacy.Candidates, c => Assert.Single(c.Faults));
    }

    [Fact]
    public async Task ASearchRedeliversOnlyAWriteThatCommitted()
    {
        // A redelivery repeats what a delivery did, so a search places it only where the write committed in every
        // arm, as it places late.
        async Task<string[]> Placed(bool commits)
        {
            var scenario = new Body(async trial =>
            {
                await trial.WriteAsync("pay", _ => Task.FromResult(new Receipt<bool>(true, commits)));
                return new Dictionary<string, int> { ["payments"] = 0 };
            });
            var found = await Host(scenario).ExploreAsync(Experiment.Parse(Definition(null)), "any", 1);
            return [.. found.Candidates.Select(c => c.Faults[0].Kind)];
        }

        Assert.DoesNotContain("redeliver", await Placed(false));
        // Negative control: the same write that commits is redelivered.
        Assert.Contains("redeliver", await Placed(true));
    }

    [Fact]
    public async Task TheSameCallIsOfferedOnlyWhenEveryArmContinuedIt()
    {
        // The handler continues the call in trial 1 and fails it in trial 2: the candidate passes, but only one arm
        // holds the call open after it.
        AsyncLocal<Dictionary<int, int>?> noted = new();

        async Task<(int, FaultPhase)[]> Offered(IReadOnlySet<int> fails)
        {
            var scenario = new Body(async trial =>
            {
                Dictionary<int, int> mine = [];
                noted.Value = mine;
                try
                {
                    await trial.WriteAsync("pay", _ =>
                    {
                        int attempt = trial.Attempt ?? 0;
                        if (mine.Remove(attempt, out int rule)) trial.Expose(attempt, rule, true);
                        return Task.FromResult(new Receipt<bool>(true, true));
                    });
                }
                catch (InjectedFault) { }
                return new Dictionary<string, int> { ["payments"] = 1 };
            });
            FaultHandler tag = (context, _) =>
            {
                if (fails.Contains(context.Trial)) return ValueTask.FromResult(FaultEffect.Fail);
                noted.Value![context.Attempt] = context.Rule;
                return ValueTask.FromResult(FaultEffect.Continue);
            };
            var registry = new ScenarioRegistry();
            registry.Register("pay", new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Write }, _ => scenario);
            var runner = new Runner(registry, new Dictionary<string, FaultHandler> { ["tag"] = tag });
            var plan = runner.Parse(Definition(JsonNode.Parse("""
                {"trials": 2, "faults": [{"kind": "tag", "operation": "pay"}]}
                """)));
            var found = await runner.ExploreAsync(plan, "any");
            Assert.NotNull(found.Boundary);
            return [.. found.Boundary.Calls.Where(c => c.Phase is not null).Select(c => (c.After, c.Phase!.Value))];
        }

        Assert.Empty(await Offered(new HashSet<int> { 2 }));
        // Negative control: when both arms continue it, the call is offered again.
        Assert.Equal([(4, FaultPhase.Admit)], await Offered(new HashSet<int>()));
    }
}

/// <summary>The command line with the kinds a built-in target's host registers, on the process-wide console.</summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class RedeliverConsoleTests
{
    [Fact]
    public async Task TheCommandLineRegistersTheTargetsKinds()
    {
        // A definition of the delivery target names lost_key, which its host registers: validate, run and explore
        // read it with that kind.
        string refund = Path.Combine(FactsTests.Root.FullName, "experiments", "delivery", "refund.json");
        var root = Directory.CreateTempSubdirectory("perturb-test-").FullName;
        var (console, errors) = (Console.Out, Console.Error);
        try
        {
            Console.SetOut(new StringWriter());
            Console.SetError(new StringWriter());
            Assert.Equal(0, await Commands.ExecuteAsync(["validate", refund]));
            Assert.Equal(1, await Commands.ExecuteAsync(["run", refund, "--variant", "broken", "--out", Path.Combine(root, "b")]));
            Assert.Equal(0, await Commands.ExecuteAsync(["run", refund, "--variant", "fixed", "--out", Path.Combine(root, "f")]));
            Assert.Equal(1, await Commands.ExecuteAsync(["explore", refund, "--variant", "broken", "--out",
                Path.Combine(root, "e")]));
            Assert.Equal(1, await Commands.ExecuteAsync(["verify-search", Path.Combine(root, "e", "explore.json")]));
            // Another target registers no kinds, so lost_key is unknown there.
            var other = JsonNode.Parse(File.ReadAllBytes(refund))!;
            other["target"] = "refund";
            other["faults"]![0]!["operation"] = "issue_refund";
            other["faults"]![1]!["operation"] = "issue_refund";
            string path = Path.Combine(root, "other.json");
            File.WriteAllText(path, other.ToJsonString());
            Assert.Equal(2, await Commands.ExecuteAsync(["validate", path]));
        }
        finally
        {
            Console.SetOut(console);
            Console.SetError(errors);
            Directory.Delete(root, recursive: true);
        }
    }
}
