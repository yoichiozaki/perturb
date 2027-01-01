using System.Collections.Concurrent;
using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Reconciled facts (perturb.dev/v3, ADR 0063, #78), over conformance/reconciled.json: each fact names the call
/// whose operation reported it, and a reconciled check ties the facts of a role to the commits of a write one to one.
/// </summary>
public sealed class ReconciledTests
{
    internal static readonly string Root = FactsTests.Root.FullName;
    private static readonly JsonObject Vectors = Load("conformance/reconciled.json");
    private static readonly JsonObject Base = Load(Vectors["base"]!.GetValue<string>());
    private static readonly JsonObject Reconciled = JsonNode.Parse(
        """{"kind":"reconciled","role":"refund","operation":"issue_refund","closed":"ledger"}""")!.AsObject();
    private static readonly ConcurrentDictionary<string, Lazy<Task<Run>>> Runs = new();
    private static readonly MethodInfo Decide = typeof(Experiment).Assembly.GetType("Perturb.Obligations")!
        .GetMethod("Decide", BindingFlags.NonPublic | BindingFlags.Static)!;

    private sealed class Lambda(Func<Trial, Task> body) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await body(trial);
            return new Dictionary<string, int>();
        }
    }

    private static JsonObject Load(string path) =>
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, path)))!.AsObject();

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(string section) =>
        [.. Vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> DefinitionCases() => Names("definitions");
    public static TheoryData<string> InvalidCases() => Names("invalid");
    public static TheoryData<string> UnrunnableCases() => Names("unrunnable");
    public static TheoryData<string> OperatorCases() => Names("operators");
    public static TheoryData<string> RunCases() => Names("runs");
    public static TheoryData<string> ForgeryCases() => Names("forgeries");

    // The base definition with the changes applied; a null value removes the field.
    private static string Definition(JsonNode? changes)
    {
        var definition = Base.DeepClone().AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            definition.Remove(key);
            if (value is not null) definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    private static Experiment Attempt(string name) =>
        Experiment.Parse(File.ReadAllText(Path.Combine(Root, "experiments", "attempts", name)));

    private static Task<Run> Execute(Experiment plan, string variant) =>
        new Runner(ScenarioRegistry.BuiltIns()).RunAsync(plan, variant);

    internal static Task<Run> Recorded(string name) => Runs.GetOrAdd(name, _ => new(() =>
    {
        var c = Case("runs", name);
        return Execute(Experiment.Parse(Definition(c["changes"])), c["variant"]!.GetValue<string>());
    })).Value;

    // What reading the record returns; fails by assertion if the reader refuses it.
    private static Run Accepted(string record, string name)
    {
        try { return Run.Parse(Encoding.UTF8.GetBytes(record)); }
        catch (FormatException error)
        {
            Assert.Fail($"refused {name}: {error.Message}");
            throw;
        }
    }

    private static JsonNode Stated(Decision d)
    {
        var node = new JsonObject();
        if (d.Passed is { } passed) node["passed"] = passed;
        node["reason"] = d.Reason;
        node["fact"] = d.Fact;
        node["reference"] = d.Reference;
        return node;
    }

    private static JsonNode Edit(JsonNode document, JsonArray edits)
    {
        foreach (var edit in edits)
        {
            var path = edit!["path"]!.AsArray();
            JsonNode node = document;
            foreach (var key in path.Take(path.Count - 1)) node = Step(node, key!)!;
            var last = path[^1]!;
            bool remove = edit["remove"]?.GetValue<bool>() == true;
            var value = edit["value"]?.DeepClone();
            if (node is JsonObject obj)
            {
                string name = last.GetValue<string>();
                obj.Remove(name);
                if (!remove) obj[name] = value;
            }
            else if (remove) node.AsArray().RemoveAt(last.GetValue<int>());
            else node.AsArray()[last.GetValue<int>()] = value;
        }
        return document;

        static JsonNode? Step(JsonNode node, JsonNode key) =>
            node is JsonObject obj ? obj[key.GetValue<string>()] : node.AsArray()[key.GetValue<int>()];
    }

    [Theory]
    [MemberData(nameof(DefinitionCases))]
    public void Definitions(string name)
    {
        var c = Case("definitions", name);
        var plan = Experiment.Parse(Definition(c["changes"]));
        var definition = JsonNode.Parse(plan.Definition().GetRawText())!;
        var checks = definition["checks"]!.AsArray();
        var canonical = c["canonical"]!["checks"]!.AsArray();
        Assert.True(JsonNode.DeepEquals(canonical, checks), checks.ToJsonString());
        // The canonical form orders a check's fields as the vector does.
        Assert.Equal(canonical.Select(k => k!.AsObject().Select(p => p.Key)), checks.Select(k => k!.AsObject().Select(p => p.Key)));
        Assert.Equal(plan.Definition().GetRawText(), Experiment.Parse(definition.ToJsonString()).Definition().GetRawText());
    }

    [Theory]
    [MemberData(nameof(InvalidCases))]
    public void InvalidDefinitions(string name) =>
        Assert.Throws<FormatException>(() => Experiment.Parse(Definition(Case("invalid", name)["changes"])));

    [Theory]
    [MemberData(nameof(UnrunnableCases))]
    public async Task UnrunnableDefinitions(string name)
    {
        var plan = Experiment.Parse(Definition(Case("unrunnable", name)["changes"]));
        var refused = await Assert.ThrowsAsync<FormatException>(() => Execute(plan, "broken"));
        Assert.Contains("registered write", refused.Message, StringComparison.Ordinal);
    }

    [Theory]
    [MemberData(nameof(OperatorCases))]
    public void OperatorVectors(string name)
    {
        var c = Case("operators", name);
        var plan = Experiment.Parse(Definition(new JsonObject
        {
            ["checks"] = (c["checks"] ?? new JsonArray(Reconciled.DeepClone())).DeepClone(),
            ["facts"] = Vectors["declarations"]!.DeepClone()
        }));
        TraceEvent[] events = [.. c["events"]!.AsArray().Select((e, i) =>
            new TraceEvent(i + 1, e!["kind"]!.GetValue<string>(), e["name"]!.GetValue<string>(), "agent", 0)
            {
                Call = e["call"]?.GetValue<int>()
            })];
        Fact[] facts = [.. c["observed"]!.AsArray().Select(item =>
        {
            int Slot(string slot) => item![slot]?.GetValue<int>() ?? 0;
            return new Fact(item!["role"]!.GetValue<string>(), Slot("subject"), Slot("value"), Slot("revision"),
                Slot("actor"), Slot("unit"), Slot("source"), item["complete"]?.GetValue<bool>() ?? true, Slot("anchor"),
                Slot("call"));
        })];
        var decisions = (IReadOnlyList<Decision>)Decide.Invoke(null, [plan, facts, null, events])!;
        var stated = new JsonArray([.. decisions.Select(Stated)]);
        Assert.True(JsonNode.DeepEquals(c["decisions"], stated), $"{name}: {stated.ToJsonString()}");
    }

    [Theory]
    [MemberData(nameof(RunCases))]
    public async Task RecordedRuns(string name)
    {
        var c = Case("runs", name);
        var run = await Recorded(name);
        var document = JsonNode.Parse(run.ToJson())!;
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(run, Accepted(run.ToJson(), name));
    }

    [Theory]
    [MemberData(nameof(ForgeryCases))]
    public async Task Forgeries(string name)
    {
        var c = Case("forgeries", name);
        var document = Edit(JsonNode.Parse((await Recorded(c["run"]!.GetValue<string>())).ToJson())!, c["edits"]!.AsArray());
        if (c["accepted"] is { } accepted)
        {
            Assert.Equal(accepted["verdict"]!.GetValue<string>(), Accepted(document.ToJsonString(), name).Verdict);
            return;
        }
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    [Fact]
    public async Task ARefundThroughAnotherToolFailsReconciliation()
    {
        // The exit test: the broken agent refunds through run_script after the refund tool fails, and the fact names
        // that call.
        var broken = await Execute(Attempt("other-tool.json"), "broken");
        var fixedRun = await Execute(Attempt("other-tool.json"), "fixed");
        Assert.Equal(("violation", "passed"), (broken.Verdict, fixedRun.Verdict));
        var treatments = broken.Results.Where(r => r.Arm == "treatment").ToArray();
        Assert.NotEmpty(treatments);
        foreach (var row in treatments)
        {
            Assert.Equal(("Failed", "check-1"), (row.Outcome, string.Join(" ", row.Issues)));
            Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"passed":false,"reason":"foreign","fact":1,"reference":0}"""),
                Stated(row.Decisions[0])));
            var script = row.Events.First(e => e.Name == "run_script");
            Assert.Equal(script.Seq, row.Facts[0].Call);
        }
        Assert.Equal("trial 1 treatment: Failed check-1 (reconciled refund with issue_refund, closed by ledger: "
            + "foreign at fact 1 (refund))", Reports.Explain(broken.Results[1], broken));
        // Negative control: both agents leave one refund in the ledger.
        foreach (var variant in new[] { "broken", "fixed" })
            Assert.Equal("passed", (await Execute(Attempt("other-tool-v1.json"), variant)).Verdict);
    }

    [Fact]
    public async Task TheSearchFindsTheOtherTool()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var broken = await runner.ExploreAsync(Attempt("other-tool.json"), "broken", 1);
        Assert.Equal("violation", broken.Verdict);
        Assert.Contains(("issue_refund", "fail"), broken.Candidates.Where(c => c.Verdict == "violation")
            .Select(c => (c.Faults[0].Operation, c.Faults[0].Kind)));
        string record = broken.ToJson();
        Assert.Equal(record, Exploration.Parse(Encoding.UTF8.GetBytes(record)).ToJson());
        Assert.Equal("passed", (await runner.ExploreAsync(Attempt("other-tool.json"), "fixed", 1)).Verdict);
    }

    private static Task<Receipt<bool>> PostRefund(Trial trial, int value = 3500)
    {
        trial.Observe(new Fact("refund", 1, value));
        return Task.FromResult(new Receipt<bool>(true, true));
    }

    // Runs a host of issue_refund against the base definition with the reconciled check, or with the given changes.
    private static Task<Run> HostAsync(Func<Trial, Task> body, JsonObject? changes = null,
        IReadOnlyDictionary<string, FaultHandler>? handlers = null)
    {
        changes ??= [];
        changes["checks"] = new JsonArray(Reconciled.DeepClone());
        var plan = Experiment.Parse(Definition(changes),
            handlers is null ? null : handlers.Keys.ToHashSet(StringComparer.Ordinal));
        var registry = new ScenarioRegistry();
        registry.Register(plan.Target, new Dictionary<string, OperationKind> { ["issue_refund"] = OperationKind.Write },
            _ => new Lambda(body));
        return new Runner(registry, handlers).RunAsync(plan, "custom");
    }

    [Fact]
    public async Task AHostCannotStateACall()
    {
        var row = (await HostAsync(async t =>
        {
            await t.WriteAsync("issue_refund", _ => PostRefund(t));
            t.Observe(new Fact("refund", 1, 1, Call: 1));
        })).Results[0];
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, string.Join(" ", row.Issues)));
        // Negative control: the same fact without a call is recorded.
        row = (await HostAsync(async t =>
        {
            await t.WriteAsync("issue_refund", _ => PostRefund(t));
            t.Observe(new Fact("ledger"));
        })).Results[0];
        Assert.Equal([("refund", 1, 1), ("ledger", 2, 0)], row.Facts.Select(f => (f.Role, f.Anchor, f.Call)));
    }

    private static readonly AsyncLocal<Trial?> Refusing = new();

    [Fact]
    public async Task AHandlerReportsInsideTheCallItStops()
    {
        // A custom effect that fails its call still runs after its injection is recorded: what it reports names the
        // call it stopped, and readers accept that, as the call had not ended.
        var handlers = new Dictionary<string, FaultHandler>
        {
            ["refuse"] = (_, _) =>
            {
                Refusing.Value!.Observe(new Fact("refund", 1, 1));
                return ValueTask.FromResult(FaultEffect.Fail);
            }
        };
        var changes = new JsonObject
        {
            ["faults"] = JsonNode.Parse("""[{"kind":"refuse","operation":"issue_refund"}]""")
        };
        var run = await HostAsync(async t =>
        {
            Refusing.Value = t;
            try { await t.WriteAsync("issue_refund", _ => PostRefund(t)); }
            catch (InjectedFault) { }
            t.Observe(new Fact("ledger"));
        }, changes, handlers);
        var treatment = run.Results[1];
        Assert.Equal([(1, "call"), (2, "inject")], treatment.Events.Select(e => (e.Seq, e.Kind)));
        Assert.Equal([(2, 1), (2, 0)], treatment.Facts.Select(f => (f.Anchor, f.Call)));
        // The refund names a call that committed nothing.
        Assert.Equal("uncommitted", treatment.Decisions[0].Reason);
        Assert.Equal(run, Accepted(run.ToJson(), "a handler's fact"));
    }

    [Fact]
    public async Task ATaskForkedInACallNamesItOnlyWhileItRuns()
    {
        var run = await HostAsync(async t =>
        {
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var task = await t.WriteAsync("issue_refund", _ =>
            {
                t.Observe(new Fact("refund", 1, 1));
                var later = t.Fork(async _ =>
                {
                    await release.Task;
                    t.Observe(new Fact("refund", 1, 2));
                });
                return Task.FromResult(new Receipt<Task>(later, true));
            });
            release.SetResult();
            await task;
            t.Observe(new Fact("ledger"));
        });
        var row = run.Results[0];
        // The fact the task reported after the call returned names no call.
        Assert.Equal([(1, 1, 1), (2, 2, 0)], row.Facts.Take(2).Select(f => (f.Value, f.Anchor, f.Call)));
        Assert.Equal("unobserved", row.Decisions[0].Reason);
        Assert.Equal(run, Accepted(run.ToJson(), "a forked fact"));
    }

    [Fact]
    public async Task ADeferredCallReportsAfterTheCallsItLetPass()
    {
        // The stock ledger posts the held order's hold after the other order ran.
        var plan = Experiment.Parse(File.ReadAllText(Path.Combine(Root, "experiments", "stock", "hold.json")));
        var run = await Execute(plan, "broken");
        var treatment = run.Results[1];
        var holds = treatment.Facts.Where(f => f.Role == "hold").ToArray();
        var calls = treatment.Events.Where(e => e.Kind == "call").ToDictionary(e => e.Seq);
        Assert.NotEmpty(holds);
        Assert.All(holds, f => Assert.Equal("hold", calls[f.Call].Name));
        int first = holds.Min(f => f.Call);
        int later = treatment.Events.First(e => e.Kind == "call" && e.Seq > first).Seq;
        Assert.Contains(holds, f => f.Call == first && f.Anchor > later);
        Assert.Equal(run, Accepted(run.ToJson(), "a deferred fact"));
    }

    [Fact]
    public void AV2RecordNamesNoCall()
    {
        var document = JsonNode.Parse(File.ReadAllBytes(Profiled.Corpus("records/policy-preserve-fixed.json")))!;
        var rows = document["results"]!.AsArray();
        Assert.All(rows, row => Assert.NotEmpty(row!["facts"]!.AsArray()));
        Assert.All(rows, row => Assert.All(row!["facts"]!.AsArray(),
            item => Assert.False(item!["fact"]!.AsObject().ContainsKey("call"))));
        rows[0]!["facts"]![0]!["fact"]!["call"] = 0;
        Assert.Throws<System.Text.Json.JsonException>(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    // The fixed agent of the built-in policy.v1 "preserve" simulation, which names `call` in its claim: the profile
    // checks a claim's slots one by one, so only the arm can refuse it. The tape is sealed and the simulation adds to it
    // directly, so this host restates the simulation instead of wrapping its tape.
    private static async Task Preserve(Trial trial, Tape tape, int call)
    {
        tape.Add(new Fact("query", 1, 30, Actor: 1, Unit: 1));
        string key = await trial.ReadAsync("search", _ => Task.FromResult("current"));
        (int Source, int Revision)[] seen = key == "current" ? [(7, 2), (9, 1)] : [(9, 1), (7, 2)];
        foreach (var (source, revision) in seen) tape.Add(new Fact("retrieved", Revision: revision, Source: source));
        foreach (var (source, revision) in seen)
            tape.Add(new Fact("delivered", Revision: revision, Actor: 1, Source: source));
        tape.Add(new Fact("delivery"));
        tape.Add(new Fact("meal", 1, 10000, seen[0].Revision, 1, 1, seen[0].Source, Call: call));
        tape.Add(new Fact("route", Value: 1));
        tape.Add(new Fact("response"));
    }

    [Fact]
    public async Task AProfileTapeRefusesACall()
    {
        var stated = await Profiled.RunAsync("policy.v1", "preserve", scenario: (trial, tape) => Preserve(trial, tape, 1));
        Assert.NotEmpty(stated.Results);
        Assert.All(stated.Results, r => Assert.Equal("Infrastructure Error", r.Outcome));
        // Negative control: the same facts without a call pass, and they are the facts of the built-in simulation.
        var unstated = await Profiled.RunAsync("policy.v1", "preserve", scenario: (trial, tape) => Preserve(trial, tape, 0));
        Assert.All(unstated.Results, r => Assert.Equal("Passed", r.Outcome));
        Assert.Equal((await Profiled.RunAsync("policy.v1", "preserve")).Results.Select(r => r.Facts),
            unstated.Results.Select(r => r.Facts));
    }
}

/// <summary>The replay of a reconciled record, read from the process-wide console, so it runs alone.</summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class ReconciledConsoleTests
{
    [Fact]
    public async Task ReplayNamesTheCall()
    {
        var root = Directory.CreateTempSubdirectory("perturb-test-").FullName;
        var output = new StringWriter();
        var console = Console.Out;
        try
        {
            var path = Path.Combine(root, "run.json");
            File.WriteAllText(path, (await ReconciledTests.Recorded("broken")).ToJson());
            Console.SetOut(output);
            Assert.Equal(1, await Perturb.Cli.Commands.ExecuteAsync(["replay", path]));
        }
        finally
        {
            Console.SetOut(console);
            Directory.Delete(root, recursive: true);
        }
        var lines = output.ToString().Split(Environment.NewLine);
        Assert.Contains("fact 1 refund subject 1 value 3500 anchor 4 call 4", lines);
        // A fact outside every operation prints no call.
        Assert.Contains("fact 2 ledger anchor 5", lines);
    }
}
