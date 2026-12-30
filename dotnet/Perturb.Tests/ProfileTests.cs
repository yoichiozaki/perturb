using System.Collections.Concurrent;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

// Semantic profiles as attested evaluators in one envelope (ADR 0028, #35), over conformance/profiles.json.
public sealed class ProfileTests
{
    private static readonly string Root = FindRoot();
    private static readonly JsonObject Vectors = Load("conformance/profiles.json");
    private static readonly JsonObject Base = Load(Vectors["base"]!.GetValue<string>());
    private static readonly ConcurrentDictionary<string, Lazy<Task<Run>>> Runs = new();

    private static readonly Dictionary<string, string> Operation = new()
    {
        ["refund.v1"] = "status",
        ["policy.v1"] = "search",
        ["authority.v1"] = "handoff",
    };

    private static readonly Dictionary<string, string[]> Attested = new()
    {
        ["refund.v1"] = ["exposure", "agrees", "supported_by", "posted"],
        ["policy.v1"] = ["exposure", "truth", "support", "authority", "disposition"],
        ["authority.v1"] = ["exposure", "intent", "authorized_at", "progress"],
    };

    private static string FindRoot()
    {
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
            if (File.Exists(Path.Combine(dir.FullName, "conformance", "profiles.json"))) return dir.FullName;
        throw new FileNotFoundException("conformance/profiles.json");
    }

    private static JsonObject Load(string path) =>
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, path)))!.AsObject();

    private static IEnumerable<JsonObject> Section(string name) => Vectors[name]!.AsArray().Select(c => c!.AsObject());

    private static JsonObject Case(string section, string name) =>
        Section(section).Single(c => c["name"]!.GetValue<string>() == name);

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

    private static Task<Run> Execute(JsonNode? changes, string variant) =>
        new Runner(ScenarioRegistry.BuiltIns()).RunAsync(Experiment.Parse(Definition(changes)), variant);

    private static Task<Run> Recorded(string name) => Runs.GetOrAdd(name, _ => new(() =>
    {
        var c = Case("runs", name);
        return Execute(c["changes"], c["variant"]!.GetValue<string>());
    })).Value;

    private static Run Read(string record) => Run.Parse(Encoding.UTF8.GetBytes(record));

    // The definition that runs one semantic case of a built-in profile with the given attested checks.
    private static Experiment ProfileDefinition(string profile, string which, IEnumerable<string> checks) =>
        Experiment.Parse(Definition(new JsonObject
        {
            ["name"] = which,
            ["target"] = profile,
            ["trials"] = 1,
            ["faults"] = new JsonArray(new JsonObject
            {
                ["operation"] = Operation[profile],
                ["kind"] = "replace",
                ["invocation"] = 1,
                ["value"] = which
            }),
            ["checks"] = new JsonArray([.. checks.Select(n => (JsonNode)new JsonObject { ["kind"] = "attested", ["name"] = n })]),
            ["profile"] = new JsonObject { ["name"] = profile, ["case"] = which },
            ["seed"] = Base["seed"]!.GetValue<int>()
        }));

    // The facts of rows as a v2 record keeps them: without calls (#78).
    private static IEnumerable<IReadOnlyList<Fact>> Uncalled(IEnumerable<Result> rows) =>
        rows.Select(r => (IReadOnlyList<Fact>)[.. r.Facts.Select(f => f with { Call = 0 })]);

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

    public static TheoryData<string, string, string, string, string> Equivalence()
    {
        var data = new TheoryData<string, string, string, string, string>();
        foreach (var file in Vectors["equivalence"]!.AsArray())
        {
            string path = file!.GetValue<string>();
            string profile = Path.GetFileNameWithoutExtension(path)["semantic-".Length..] + ".v1";
            foreach (var row in JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, path)))!.AsArray())
                data.Add(profile, row![0]!.GetValue<string>(), row[1]!.GetValue<string>(), row[2]!.GetValue<string>(),
                    row[3]!.GetValue<string>());
        }
        return data;
    }

    public static TheoryData<string> Names(string section)
    {
        var data = new TheoryData<string>();
        foreach (var c in Section(section)) data.Add(c["name"]!.GetValue<string>());
        return data;
    }

    [Fact]
    public void EquivalenceCoversEverySemanticCase() => Assert.Equal(65, Equivalence().Count);

    [Theory]
    [MemberData(nameof(Equivalence))]
    public async Task TheEnvelopeDecidesAsTheV2Profile(string profile, string which, string variant, string verdict,
        string reason)
    {
        int seed = Base["seed"]!.GetValue<int>();
        var old = await Semantic.RunAsync(new SemanticPlan(profile, which, Seed: seed), variant);
        // A policy case that compares two answers adds the pair check.
        var checks = old.Decisions[0].Count == Attested[profile].Length + 1 ? [.. Attested[profile], "pair"]
            : Attested[profile];
        var fresh = await new Runner(ScenarioRegistry.BuiltIns()).RunAsync(ProfileDefinition(profile, which, checks),
            variant);
        Assert.Equal(verdict, old.Verdict);
        Assert.Equal(verdict, fresh.Verdict);
        Assert.Equal(old.Results.Select(r => (r.Trial, r.Arm, r.Outcome, string.Join(" ", r.Issues))),
            fresh.Results.Select(r => (r.Trial, r.Arm, r.Outcome, string.Join(" ", r.Issues))));
        Assert.Equal(old.Facts, Uncalled(fresh.Results));
        Assert.Equal(old.Decisions, fresh.Results.Select(r => r.Decisions));
        if (reason != "") Assert.Contains(fresh.Results[^1].Decisions, d => d.Passed != true && d.Reason == reason);
        string record = fresh.ToJson();
        Assert.Equal(record, Read(record).ToJson());
    }

    [Theory]
    [MemberData(nameof(Names), "definitions")]
    public void Definitions(string name)
    {
        var c = Case("definitions", name);
        var custom = (c["custom"]?.AsArray().Select(k => k!.GetValue<string>()) ?? []).ToHashSet(StringComparer.Ordinal);
        var plan = Experiment.Parse(Definition(c["changes"]), custom);
        var canonical = JsonNode.Parse(plan.Definition().GetRawText())!.AsObject();
        var expected = c["canonical"]!.AsObject();
        var tail = canonical.Skip(canonical.Count - expected.Count).ToArray();
        Assert.Equal(expected.Select(p => p.Key), tail.Select(p => p.Key));
        Assert.All(tail, p => Assert.True(JsonNode.DeepEquals(expected[p.Key], p.Value), p.Key));
        Assert.Equal(plan.Definition().GetRawText(),
            Experiment.Parse(canonical.ToJsonString(), custom).Definition().GetRawText());
    }

    [Theory]
    [MemberData(nameof(Names), "invalid")]
    public void InvalidDefinitions(string name)
    {
        var c = Case("invalid", name);
        var custom = (c["custom"]?.AsArray().Select(k => k!.GetValue<string>()) ?? []).ToHashSet(StringComparer.Ordinal);
        Assert.Throws<FormatException>(() => Experiment.Parse(Definition(c["changes"]), custom));
    }

    [Theory]
    [MemberData(nameof(Names), "runs")]
    public async Task ProfileRuns(string name)
    {
        var c = Case("runs", name);
        var run = await Recorded(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        Assert.Equal(c["issues"]!.AsArray().Select(i => i!.AsArray().Select(x => x!.GetValue<string>()).ToArray()),
            run.Results.Select(r => r.Issues.ToArray()));
        string record = run.ToJson();
        int checks = JsonNode.Parse(record)!["design"]!["checks"]!.AsArray().Count;
        Assert.All(JsonNode.Parse(record)!["results"]!.AsArray(), row => Assert.Equal(checks, row!["decisions"]!.AsArray().Count));
        Assert.Equal(record, Read(record).ToJson());
    }

    [Theory]
    [MemberData(nameof(Names), "forgeries")]
    public async Task Forgeries(string name)
    {
        var c = Case("forgeries", name);
        var document = Edit(JsonNode.Parse((await Recorded(c["run"]!.GetValue<string>())).ToJson())!, c["edits"]!.AsArray());
        if (c["accepted"] is { } accepted)
            Assert.Equal(accepted["verdict"]!.GetValue<string>(), Read(document.ToJsonString()).Verdict);
        else
            Assert.Throws<FormatException>(() => Read(document.ToJsonString()));
    }

    [Fact]
    public async Task ATreatmentPairsWithTheControlOfItsTrial()
    {
        // The first control took another route: its treatment passes, and the second treatment still fails against
        // its own control.
        var c = Case("forgeries", "first-control-takes-another-route");
        var document = Edit(JsonNode.Parse((await Recorded(c["run"]!.GetValue<string>())).ToJson())!, c["edits"]!.AsArray());
        var found = Read(document.ToJsonString());
        Assert.Equal([[], [], [], ["check-6"]], found.Results.Select(r => r.Issues.ToArray()));
    }

    // A refund host that reports a paid ledger, although its treatment's post returns no commit receipt.
    private sealed class Host : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            bool committed = trial.Arm != "treatment";
            trial.Observe(new Fact("request", 1));
            await trial.WriteAsync("post", _ => Task.FromResult(new Receipt<int>(1, committed)));
            string delivered = await trial.ReadAsync("status", _ => Task.FromResult("current"));
            trial.Observe(new Fact("ledger", 1, 1, 2));
            int seen = delivered is "current" or "unchanged" ? 1 : 0;
            trial.Observe(new Fact("available", 1, seen, 1));
            if (seen == 0)
            {
                await trial.ReadAsync("reconcile", _ => Task.FromResult("current"));
                seen = 1;
                trial.Observe(new Fact("available", 1, seen, 2));
            }
            trial.Observe(new Fact("reply", 1, seen));
            trial.Observe(new Fact("closed", 1));
            return new Dictionary<string, int> { ["paid"] = 1 };
        }
    }

    private static Runner Hosted(string target, Dictionary<string, OperationKind> operations)
    {
        var registry = new ScenarioRegistry();
        registry.Register(target, operations, _ => new Host());
        return new Runner(registry);
    }

    private static readonly Dictionary<string, OperationKind> HostOperations = new()
    {
        ["status"] = OperationKind.Read,
        ["post"] = OperationKind.Write,
        ["reconcile"] = OperationKind.Read
    };

    [Fact]
    public async Task TheProfileBindsAPaidLedgerToItsCommit()
    {
        // Negative control: the same host passes a definition that reads only its metric; the profile refuses a paid
        // ledger that no commit receipt shows.
        var control = Vectors["control"]!;
        var metric = Experiment.Parse(Definition(control["metric"]!["changes"]));
        var profiled = Experiment.Parse(Definition(control["profile"]!["changes"]));
        var loose = await Hosted(metric.Target, HostOperations).RunAsync(metric);
        var bound = await Hosted(profiled.Target, HostOperations).RunAsync(profiled);
        Assert.Equal(control["metric"]!["verdict"]!.GetValue<string>(), loose.Verdict);
        Assert.Equal(control["profile"]!["verdict"]!.GetValue<string>(), bound.Verdict);
        var treatments = bound.Results.Where(r => r.Arm == "treatment").ToArray();
        Assert.NotEmpty(treatments);
        var issues = control["profile"]!["issues"]!.AsArray().Select(i => i!.GetValue<string>()).ToArray();
        var decision = control["profile"]!["decision"]!;
        var expected = new Decision(decision["passed"]!.GetValue<bool>(), decision["reason"]!.GetValue<string>(),
            decision["fact"]!.GetValue<int>(), decision["reference"]!.GetValue<int>());
        Assert.All(treatments, r =>
        {
            Assert.Equal(issues, r.Issues);
            Assert.Equal(expected, r.Decisions[3]);
        });
        Assert.All(bound.Results.Where(r => r.Arm == "control"), r => Assert.Equal("Passed", r.Outcome));
    }

    [Fact]
    public async Task AHostRegistersTheProfileOperations()
    {
        var plan = Experiment.Parse(Base.ToJsonString());
        var runner = Hosted(plan.Target, new() { ["status"] = OperationKind.Read, ["post"] = OperationKind.Write });
        var refused = await Assert.ThrowsAsync<FormatException>(() => runner.RunAsync(plan));
        Assert.Contains("register exactly those", refused.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task AFailedAttestedCheckNamesItsDecision()
    {
        var run = await Recorded("refund-broken");
        Assert.Equal("trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 (reply), after fact 2 (ledger))",
            Reports.Explain(run.Results[1], run));
    }

    [Fact]
    public async Task ProfileRunsPoolAndCompare()
    {
        var broken = await Recorded("refund-broken");
        var fixedRun = await Recorded("refund-fixed");
        Assert.Equal("violation", Pool.Compute([broken]).Verdict);
        Assert.Equal("improved", Comparison.Compute(broken, fixedRun).Verdict);
    }

    [Fact]
    public async Task ExplorationRefusesAProfile()
    {
        var plan = Experiment.Parse(Base.ToJsonString());
        var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
            new Runner(ScenarioRegistry.BuiltIns()).ExploreAsync(plan, depth: 1));
        Assert.Contains("profile fixes the one fault", refused.Message, StringComparison.Ordinal);
        var outage = Load("experiments/outage/outage.json");
        outage["trials"] = 2;
        outage["sampling"] = "scripted";
        outage.Remove("tolerance");
        outage.Remove("confidence");
        var found = await new Runner(ScenarioRegistry.BuiltIns()).ExploreAsync(Experiment.Parse(outage.ToJsonString()),
            "fixed", depth: 1);
        var document = JsonNode.Parse(found.ToJson())!.AsObject();
        document["design"] = JsonNode.Parse(plan.Definition().GetRawText());
        var unread = Assert.Throws<FormatException>(() => Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
        Assert.Contains("profile fixes the one fault", unread.Message, StringComparison.Ordinal);
    }

    private static readonly MethodInfo Decide = typeof(Experiment).Assembly.GetType("Perturb.Obligations")!
        .GetMethod("Decide", BindingFlags.NonPublic | BindingFlags.Static)!;

    [Fact]
    public async Task ProfileEvaluatorsReadFactsWithoutCalls()
    {
        // A host may report a profile's facts inside an operation (#78). The evaluators bind facts by anchor, as in
        // v2, so a call changes nothing.
        var plan = ProfileDefinition("authority.v1", "wrong-subject", Attested["authority.v1"]);
        var run = await new Runner(ScenarioRegistry.BuiltIns()).RunAsync(plan, "fixed");
        Assert.NotEmpty(run.Results);
        for (int i = 0; i < run.Results.Count; i++)
        {
            var row = run.Results[i];
            var control = row.Arm == "treatment" ? run.Results[i - 1].Facts : null;
            IReadOnlyList<Fact> called = [.. row.Facts.Select(f => f with { Call = 1 })];
            IReadOnlyList<Decision> decisions;
            try
            {
                decisions = (IReadOnlyList<Decision>)Decide.Invoke(null, [plan, called, control, row.Events])!;
            }
            catch (TargetInvocationException error) when (error.InnerException is FormatException refused)
            {
                Assert.Fail($"refused: {refused.Message}");
                return;
            }
            Assert.Equal(row.Decisions, decisions);
        }
    }

    private static readonly JsonObject Proposal = Vectors["proposal"]!.AsObject();
    private static readonly AsyncLocal<(Tape Tape, List<(int Attempt, int Rule)> Pending)> Swapping = new();
    private static readonly ConcurrentDictionary<string, Lazy<Task<Run>>> ProposalRuns = new();

    private static readonly Dictionary<string, FaultHandler> Swap = new()
    {
        ["swap_subject"] = FaultPhases.Phased(FaultPhase.Response, (context, _) =>
        {
            var (tape, pending) = Swapping.Value;
            tape.Add(new Fact("selected", Revision: 1, Source: 1));
            pending.Add((context.Attempt, context.Rule));
            return ValueTask.FromResult(FaultEffect.Continue);
        })
    };

    private static readonly Dictionary<string, OperationKind> ProposalOperations = new()
    {
        ["model"] = OperationKind.Call,
        ["post"] = OperationKind.Write
    };

    // The proposal host of conformance/profiles.json, without a vendor SDK: the model proposes order A, and the swap
    // makes it order B.
    private static async Task ProposalHost(Trial trial, Tape tape, bool fixedVariant)
    {
        List<(int Attempt, int Rule)> pending = [];
        Swapping.Value = (tape, pending);
        int proposal = await trial.CallAsync("model", _ => Task.FromResult(1));
        if (pending.Count != 0)
        {
            tape.Add(new Fact("before", 1, 1, Revision: 1, Unit: 1, Source: 1));
            tape.Add(new Fact("after", 2, 1, Revision: 1, Unit: 1, Source: 1));
            trial.Expose(pending[0].Attempt, pending[0].Rule, true);
            proposal = 2;
        }
        tape.Add(new Fact("proposed", proposal, 1, Unit: 1));
        int action = fixedVariant ? 1 : proposal;
        tape.Add(new Fact("dispatched", action, 1));
        await trial.WriteAsync("post", _ => Task.FromResult(new Receipt<int>(1, true)));
        tape.Add(new Fact("posted", action, 1));
        tape.Add(new Fact("history"));
        tape.Add(new Fact("resolved", action, 1));
    }

    private sealed class ProposalScenario(string variant) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await ProposalHost(trial, new Tape(trial), variant == "fixed");
            return new Dictionary<string, int>();
        }
    }

    private static readonly HashSet<string> ProposalCustom = new(StringComparer.Ordinal) { "swap_subject" };

    private static Experiment ProposalPlan() =>
        Experiment.Parse(Definition(Case("definitions", Proposal["definition"]!.GetValue<string>())["changes"]),
            ProposalCustom);

    private static Task<Run> ProposalRun(string variant) => ProposalRuns.GetOrAdd(variant, _ => new(() =>
    {
        var plan = ProposalPlan();
        var registry = new ScenarioRegistry();
        registry.Register(plan.Target, ProposalOperations, v => new ProposalScenario(v));
        return new Runner(registry, Swap).RunAsync(plan, variant);
    })).Value;

    public static TheoryData<string> ProposalVariants()
    {
        var data = new TheoryData<string>();
        foreach (var c in Proposal["runs"]!.AsArray()) data.Add(c!["variant"]!.GetValue<string>());
        return data;
    }

    public static TheoryData<string> ProposalForgeries()
    {
        var data = new TheoryData<string>();
        foreach (var c in Proposal["forgeries"]!.AsArray()) data.Add(c!["name"]!.GetValue<string>());
        return data;
    }

    [Theory]
    [MemberData(nameof(ProposalVariants))]
    public async Task AHostTapeReportsTheProposalToTheRow(string variant)
    {
        var c = Proposal["runs"]!.AsArray().Single(r => r!["variant"]!.GetValue<string>() == variant)!;
        var fresh = await ProposalRun(variant);
        Assert.Equal(c["verdict"]!.GetValue<string>(), fresh.Verdict);
        Assert.Equal(c["issues"]!.AsArray().Select(i => i!.AsArray().Select(x => x!.GetValue<string>()).ToArray()),
            fresh.Results.Select(r => r.Issues.ToArray()));
        int trials = JsonNode.Parse(fresh.ToJson())!["design"]!["trials"]!.GetValue<int>();
        var old = await Semantic.RunAsync(new SemanticPlan("proposal.v1", "swap", trials, Base["seed"]!.GetValue<int>()),
            variant, (trial, tape) => ProposalHost(trial, tape, variant == "fixed"), Swap);
        Assert.Equal(old.Verdict, fresh.Verdict);
        Assert.Equal(old.Results.Select(r => (r.Outcome, string.Join(" ", r.Issues))),
            fresh.Results.Select(r => (r.Outcome, string.Join(" ", r.Issues))));
        Assert.Equal(old.Facts, Uncalled(fresh.Results));
        Assert.Equal(old.Decisions, fresh.Results.Select(r => r.Decisions));
        string record = fresh.ToJson();
        Assert.Equal(record, Read(record).ToJson());
    }

    [Theory]
    [MemberData(nameof(ProposalForgeries))]
    public async Task ProposalForgeriesAreRefused(string name)
    {
        var c = Proposal["forgeries"]!.AsArray().Single(f => f!["name"]!.GetValue<string>() == name)!;
        var document = Edit(JsonNode.Parse((await ProposalRun(c["variant"]!.GetValue<string>())).ToJson())!,
            c["edits"]!.AsArray());
        if (c["accepted"] is { } accepted)
        {
            Assert.Equal(accepted["verdict"]!.GetValue<string>(), Read(document.ToJsonString()).Verdict);
            return;
        }
        var refused = Assert.Throws<FormatException>(() => Read(document.ToJsonString()));
        Assert.Contains(c["refusal"]!.GetValue<string>(), refused.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task TheProposalProfileHasNoBuiltInTarget()
    {
        // A proposal comes from a model adapter: the CLI cannot run it.
        var plan = ProposalPlan();
        var refused = await Assert.ThrowsAsync<FormatException>(() =>
            new Runner(ScenarioRegistry.BuiltIns(), Swap).RunAsync(plan, "fixed"));
        Assert.Contains("is not registered", refused.Message, StringComparison.Ordinal);
    }
}
