using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>The tests that build harnesses on this class's shop and so share its count of sent requests; they run one
/// at a time, so a test that asserts nothing was sent sees only its own requests.</summary>
[CollectionDefinition(nameof(Harnesses))]
public sealed class Harnesses;

/// <summary>The harness that attaches Perturb to an existing agent (ADR 0037); the same cases as test_harness.py.</summary>
[Collection(nameof(Harnesses))]
public sealed class HarnessTests
{
    private const string Charged = "A customer is charged at most once";

    private static readonly IReadOnlySet<string> Garble = new HashSet<string>(StringComparer.Ordinal) { "garble" };

    /// <summary>A fresh system of record for every arm.</summary>
    public sealed class Shop : IDisposable
    {
        public static int Closed;

        public List<string> Charges { get; } = [];

        public void Dispose() => Interlocked.Increment(ref Closed);
    }

    internal delegate Task<object?> ToolFunction(IReadOnlyDictionary<string, object?> arguments,
        CancellationToken cancellationToken);

    private static Dictionary<string, ToolFunction> Toolbox(Shop shop, Wiring<Shop> wiring, string? billing = null)
    {
        var tools = new Dictionary<string, ToolFunction>(StringComparer.Ordinal);
        void Add(string name, string description, Func<IReadOnlyDictionary<string, object?>, object?> body)
        {
            var wired = wiring.Tool(name, (arguments, _) => Task.FromResult(body(arguments)), description,
                name == "charge" ? billing : null);
            tools[name] = (arguments, token) => wired(arguments, token);
        }
        Add("lookup", "Read an order.", _ => "open");
        Add("charge", "Charge an order.", arguments =>
        {
            shop.Charges.Add((string)arguments["order"]!);
            return "charged";
        });
        Add("notify", "Tell the customer.", _ => "sent");
        return tools;
    }

    /// <summary>
    /// An agent that calls its tools in order and, if <c>retries</c>, tries a failed charge once more: it cannot tell
    /// a lost reply from a failure.
    /// </summary>
    public class Clerk
    {
        private readonly IReadOnlyDictionary<string, Func<IReadOnlyDictionary<string, object?>, CancellationToken,
            Task<object?>>> tools;
        private readonly bool retries;
        private readonly Func<Task>? think;

        internal Clerk(IReadOnlyDictionary<string, ToolFunction> tools, bool retries, Func<Task>? think = null)
        {
            this.tools = tools.ToDictionary(t => t.Key,
                t => (Func<IReadOnlyDictionary<string, object?>, CancellationToken, Task<object?>>)(
                    (arguments, token) => t.Value(arguments, token)), StringComparer.Ordinal);
            this.retries = retries;
            this.think = think;
        }

        public virtual async Task RunAsync(string prompt, CancellationToken cancellationToken)
        {
            await QuietlyAsync("lookup", new() { ["order"] = "o-1" }, cancellationToken);
            for (int i = 0; i < (retries ? 2 : 1); i++)
            {
                try
                {
                    if (think is not null) await think();
                    await tools["charge"](new Dictionary<string, object?> { ["order"] = "o-1", ["amount"] = 5 },
                        cancellationToken);
                    break;
                }
                catch (InjectedFault)
                {
                }
            }
            await QuietlyAsync("notify", new() { ["text"] = "done" }, cancellationToken);
        }

        protected virtual async Task QuietlyAsync(string name, Dictionary<string, object?> arguments,
            CancellationToken cancellationToken)
        {
            try
            {
                await CallAsync(name, arguments, cancellationToken);
            }
            catch (InjectedFault)
            {
            }
        }

        protected Task<object?> CallAsync(string name, Dictionary<string, object?> arguments,
            CancellationToken cancellationToken) => tools[name](arguments, cancellationToken);

        public Task<object?> LookupAsync(CancellationToken cancellationToken) =>
            CallAsync("lookup", new() { ["order"] = "o-1" }, cancellationToken);
    }

    public sealed class Brittle : Clerk
    {
        internal Brittle(IReadOnlyDictionary<string, ToolFunction> tools, bool retries, Func<Task>? think = null)
            : base(tools, retries, think)
        {
        }

        protected override Task QuietlyAsync(string name, Dictionary<string, object?> arguments,
            CancellationToken cancellationToken) => CallAsync(name, arguments, cancellationToken);
    }

    /// <summary>An agent whose framework hands its caller the task's AggregateException, not the signal itself.</summary>
    public sealed class Grouped : Clerk
    {
        internal Grouped(IReadOnlyDictionary<string, ToolFunction> tools, bool retries, Func<Task>? think = null)
            : base(tools, retries, think)
        {
        }

        protected override async Task QuietlyAsync(string name, Dictionary<string, object?> arguments,
            CancellationToken cancellationToken)
        {
            var call = CallAsync(name, arguments, cancellationToken);
            try
            {
                await call;
            }
            catch (InjectedFault) when (call.Exception is { } aggregate)
            {
                throw aggregate;
            }
        }
    }

    /// <summary>An agent that turns the fault into its own exception.</summary>
    public sealed class Crashing : Clerk
    {
        internal Crashing(IReadOnlyDictionary<string, ToolFunction> tools, bool retries, Func<Task>? think = null)
            : base(tools, retries, think)
        {
        }

        protected override async Task QuietlyAsync(string name, Dictionary<string, object?> arguments,
            CancellationToken cancellationToken)
        {
            try
            {
                await CallAsync(name, arguments, cancellationToken);
            }
            catch (InjectedFault error)
            {
                throw new AgentCrashedException($"{name} failed", error);
            }
        }
    }

    public sealed class AgentCrashedException(string message, Exception inner) : Exception(message, inner);

    /// <summary>A clerk whose request handler raises, so the control fails.</summary>
    public sealed class Raising : Clerk
    {
        internal Raising(IReadOnlyDictionary<string, ToolFunction> tools, bool retries, Func<Task>? think = null)
            : base(tools, retries, think)
        {
        }

        public override Task RunAsync(string prompt, CancellationToken cancellationToken) =>
            throw new InvalidOperationException("down");
    }

    private const string Answer = "The request gets an answer";

    // How many requests the harnesses of these tests sent; a refused reproduction sends none.
    private static int sent;

    private static Task Send(Clerk clerk, string prompt, CancellationToken cancellationToken)
    {
        Interlocked.Increment(ref sent);
        return clerk.RunAsync(prompt, cancellationToken);
    }

    private static readonly IReadOnlyDictionary<string, Func<Shop, object?>> Probe =
        new Dictionary<string, Func<Shop, object?>> { ["charge"] = env => env.Charges.Count };

    internal static Harness<Shop, Clerk> Build(bool retries = true, bool seam = false, bool brittle = false,
        IReadOnlyCollection<string>? calls = null, string name = "shop", bool goal = true, bool grouped = false,
        bool crashing = false, bool answers = true, bool boolean = false,
        IReadOnlyDictionary<string, string>? manifest = null, string? billing = null, bool slow = false,
        bool raising = false, string? workload = null)
    {
        Clerk Agent(Shop env, Wiring<Shop> wiring)
        {
            Func<Task>? think = null;
            if (seam)
            {
                wiring.Seam("model", new Dictionary<string, FaultHandler>
                {
                    ["garble"] = (_, _) => ValueTask.FromResult(FaultEffect.Fail),
                });
                if (wiring.Faulted("model"))
                {
                    var port = new Port(wiring.Trial);
                    think = () => port.CallAsync("model", _ => Task.FromResult("ok"), wiring.Agent, offers: Garble);
                }
            }
            var tools = Toolbox(env, wiring, billing);
            return raising ? new Raising(tools, retries, think)
                : slow ? new Slow(tools, retries, think)
                : brittle ? new Brittle(tools, retries, think)
                : grouped ? new Grouped(tools, retries, think)
                : crashing ? new Crashing(tools, retries, think) : new Clerk(tools, retries, think);
        }

        var harness = Harness.Attach<Shop, Clerk>(Agent, () => new Shop(), Send, new HarnessOptions<Shop>
        {
            Name = name,
            Reads = ["lookup"],
            Commits = Probe,
            Calls = calls ?? [],
            Answers = answers,
            Manifest = manifest,
            Workload = workload,
        });
        if (boolean) harness.Invariant(Charged, env => env.Charges.Count <= 1);
        else harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        if (goal) harness.Goal("The order is charged", env => env.Charges.Count >= 1);
        return harness;
    }

    private static string Repository(params string[] parts)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine([directory.FullName, .. parts]);
            if (Path.Exists(path)) return path;
        }
        throw new FileNotFoundException(Path.Combine(parts));
    }

    private static JsonArray RuleIds() =>
        JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "rule-ids.json")))!["cases"]!.AsArray();

    public static TheoryData<int> RuleIdCases()
    {
        var data = new TheoryData<int>();
        for (int i = 0; i < RuleIds().Count; i++) data.Add(i);
        return data;
    }

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "perturb-harness-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    // The same vectors as test_harness.py: only ASCII letters are lowered, so a Turkish dotted I or a Kelvin sign
    // separates words in both SDKs (#59).
    [Theory]
    [MemberData(nameof(RuleIdCases))]
    public void ARuleIdIsTheSlugOfItsAsciiWords(int index)
    {
        var item = RuleIds()[index]!;
        string text = (string)item["text"]!;
        if (item["id"] is null)
        {
            Assert.Contains("id", Assert.Throws<ArgumentException>(() => Rule.Slug(text)).Message);
            return;
        }
        Assert.Equal((string)item["id"]!, Rule.Slug(text));
        Assert.True(Rule.Slug(text).Length <= 48);
    }

    [Fact]
    public void ATextWithoutAsciiWordsNeedsAnId()
    {
        Assert.Contains("id", Assert.Throws<ArgumentException>(() => Rule.Slug("二重請求しない")).Message);
        var harness = Build();
        harness.Invariant("二重請求しない", _ => true, id: "no-double-charge");
        Assert.Equal("no-double-charge", harness.Rules[^1].Id);
    }

    [Fact]
    public async Task CapabilitiesSayHowEachToolIsRegisteredAndWhatIsMissing()
    {
        var harness = Harness.Attach<Shop, Clerk>((env, wiring) =>
        {
            wiring.Offer([new Tool("search", ReadOnly: true), new Tool("delete", ReadOnly: false)]);
            return new Clerk(Toolbox(env, wiring), retries: false);
        }, () => new Shop(), Send, new HarnessOptions<Shop> { Commits = Probe });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        var found = await harness.CapabilitiesAsync();
        Assert.Equal(
        [
            ("search", OperationKind.Read, "metadata"),
            ("delete", OperationKind.Call, "metadata"),
            ("lookup", OperationKind.Call, "unknown"),
            ("charge", OperationKind.Write, "declared"),
            ("notify", OperationKind.Call, "unknown"),
        ], found.Tools.Select(c => (c.Tool.Name, c.Capability, c.Source)));
        string gaps = string.Join("\n", found.Gaps);
        Assert.Contains("delete: its framework says it may write", gaps);
        Assert.Contains("lookup: side effects unknown", gaps);
        Assert.Contains("the model is not wired", gaps);
        Assert.Contains("no goal", gaps);
        Assert.Contains("charge  write  declared  commit probe", found.ToString());
    }

    [Fact]
    public async Task ANameTheAgentDoesNotOfferIsRefused()
    {
        var error = await Assert.ThrowsAsync<ArgumentException>(() => Build(calls: ["refund"]).CapabilitiesAsync());
        Assert.Contains("refund is not offered by the agent", error.Message);
    }

    [Fact]
    public void AToolCannotBeBothAReadAndAWrite()
    {
        var error = Assert.Throws<ArgumentException>(() => Harness.Attach<Shop, Clerk>(
            (env, wiring) => new Clerk(Toolbox(env, wiring), false), () => new Shop(), Send,
            new HarnessOptions<Shop> { Reads = ["charge"], Commits = Probe }));
        Assert.Contains("both reads and commits", error.Message);
    }

    [Fact]
    public async Task ExplorationFindsALostReplyAndItsFindingIsARegressionTest()
    {
        int before = Volatile.Read(ref Shop.Closed);
        var found = await Build().ExploreAsync("Charge order o-1", variant: "retrying");
        Assert.Equal("violation", found.Verdict);
        var e = found.Exploration!;
        Assert.Equal(Experiment.V3, e.Design.ApiVersion);
        var group = Assert.Single(found.Groups);
        Assert.Equal("charge", group.Operation);
        Assert.Equal([Charged], group.Rules);
        var finding = group.Findings[0];
        Assert.Equal("response_loss on charge #1", finding.Trigger);
        Assert.Equal("2", finding.Violations[0].Actual);
        Assert.Contains("charge committed", finding.Steps);
        // The harness's own mark of an answer is not one of the agent's steps.
        Assert.Equal("notify called", finding.Steps[^1]);
        // Every arm and the discovery closed their environment.
        int arms = e.Candidates.Sum(c => c.Evidence.Count);
        Assert.True(Volatile.Read(ref Shop.Closed) - before > arms);
        string folder = Folder();
        try
        {
            found.Write(folder);
            string path = Path.Combine(folder, $"finding-{finding.Number}.json");
            var saved = JsonNode.Parse(File.ReadAllText(path))!;
            Assert.Equal(Experiment.V3, (string?)saved["apiVersion"]);
            Assert.Equal("response_loss", (string?)saved["faults"]![0]!["kind"]);
            Assert.Equal(Experiment.V3,
                (string?)JsonNode.Parse(File.ReadAllBytes(Path.Combine(folder, "explore.json")))!["apiVersion"]);
            string summary = found.Summary();
            Assert.Contains($"Reproduce: {path}", summary);
            Assert.Contains("Violated rule: A customer is charged at most once", summary);
            Assert.EndsWith($"Searched {e.Candidates.Count} candidates of up to 2 faults; complete.", summary);
            // The finding fails the retrying agent and passes one that does not retry.
            Assert.Equal("violation", (await Build().ReproduceAsync(path, "Charge order o-1")).Verdict);
            (await Build(retries: false).ReproduceAsync(path, "Charge order o-1")).AssertPassed();
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task TheHarnessSettlesALateChargeBeforeTheRulesMeasure()
    {
        // The charge times out and its request is still held when the agent ends; the harness completes it before
        // measuring, so the goal sees the charge.
        var late = new Fault("charge", "late") { Calls = 3 };
        var result = await Build(retries: false).RunAsync("Charge order o-1", [late]);
        result.AssertPassed();
        var treatment = result.Run.Results[1];
        var kinds = treatment.Events.Select(e => e.Kind).ToList();
        Assert.Equal(["complete", "commit"], kinds[^2..]);
        Assert.Equal("applied", treatment.Events[kinds.IndexOf("inject")].Exposure);
        // The retrying clerk charges again before the held request completes.
        Assert.Equal("violation", (await Build().RunAsync("Charge order o-1", [late])).Verdict);
    }

    [Fact]
    public async Task ASeamIsTriedOnlyAloneWhileTheToolsCombine()
    {
        var found = await Build(retries: false, seam: true).ExploreAsync("Charge order o-1");
        var e = found.Exploration!;
        Assert.Equal(["model"], e.Boundary!.Alone);
        Assert.True(e.Boundary.Combined > 0);
        var sets = e.Candidates.Select(c => c.Faults).ToArray();
        Assert.Contains("garble", sets.SelectMany(f => f).Select(f => f.Kind));
        Assert.All(sets.Where(faults => faults.Any(f => f.Operation == "model")), faults => Assert.Single(faults));
        Assert.Contains(sets, faults => faults.Count == 2);
        Assert.Contains(", trying faults on model only alone; complete.", found.Summary());
        found.AssertPassed();
    }

    [Fact]
    public async Task AnAdapterWrapsItsSeamInEveryArmButNotWhileDiscovering()
    {
        // Wiring.Faulted tells an adapter whether to wrap a seam: there is no trial to fault with while Perturb
        // discovers the agent.
        var seen = new List<(bool Discovering, bool Faulted)>();
        var harness = Harness.Attach<Shop, Clerk>((env, wiring) =>
        {
            seen.Add((wiring.Discovering, wiring.Faulted("lookup")));
            return new Clerk(Toolbox(env, wiring), false, null);
        }, () => new Shop(), Send, new HarnessOptions<Shop> { Name = "shop", Reads = ["lookup"] });
        harness.Goal("The order is charged", env => env.Charges.Count >= 1);
        await harness.RunAsync("o-1", [new Fault("lookup", "fail")], trials: 1);
        Assert.Equal((true, false), seen[0]);
        Assert.Equal([(false, true), (false, true)], seen.Skip(1));
    }

    [Fact]
    public async Task ABudgetThatRunsOutLeavesTheSearchIncomplete()
    {
        var found = await Build(retries: false, seam: true).ExploreAsync("o-1", budget: 3);
        var e = found.Exploration!;
        Assert.Equal(3, e.Candidates.Count);
        Assert.Equal("incomplete", found.Verdict);
        int pending = e.Boundary!.Budget;
        Assert.True(pending > 1);
        Assert.Contains($"; incomplete: the budget ran out with {pending} candidates pending.", found.Summary());
    }

    internal static Harness<Shop, Clerk> Cased(bool retries = true, bool slow = false,
        IReadOnlyDictionary<string, string>? manifest = null, bool raising = false, string? workload = null)
    {
        var harness = Build(retries, slow: slow, manifest: manifest, raising: raising, workload: workload);
        harness.Case("charge", "Charge order o-1");
        harness.Case("again", "Charge order o-1 again");
        return harness;
    }

    [Fact]
    public async Task EachCaseIsOneSearchWithItsOwnBudgetAndFolder()
    {
        var budgeted = await Cased().ExploreAsync(budget: 4);
        Assert.Equal(["charge", "again"], budgeted.Cases.Keys);
        Assert.Null(budgeted.Exploration);
        foreach (var (name, search) in budgeted.Cases)
        {
            Assert.Equal(name, search.Case);
            // Each case gets the whole budget, and its definition is named after it.
            Assert.Equal(4, search.Exploration!.Candidates.Count);
            Assert.Equal(name, search.Exploration.Design.Name);
            Assert.Equal("shop", search.Exploration.Design.Target);
        }
        Assert.Equal("incomplete", budgeted.Verdict);
        Assert.StartsWith("Perturb explored 2 cases of shop (custom): incomplete.\n\n" +
            "Perturb found no finding in shop, case charge (custom).\n", budgeted.Summary());
        var found = await Cased().ExploreAsync();
        Assert.Equal("violation", found.Verdict);
        Assert.Equal(found.Cases.Values.SelectMany(s => s.Findings), found.Findings);
        Assert.Equal(1, found.Cases["again"].Findings[0].Number);
        string summary = found.Summary();
        Assert.Contains("in shop, case again (custom)", summary);
        Assert.Contains("Reproduce: again/finding-1.json (call Write())", summary);
        string folder = Folder();
        try
        {
            found.Write(folder);
            foreach (var name in found.Cases.Keys)
            {
                Assert.True(File.Exists(Path.Combine(folder, name, "explore.json")));
                Assert.Equal(name, (string?)JsonNode.Parse(
                    File.ReadAllBytes(Path.Combine(folder, name, "explore.json")))!["name"]);
            }
            Assert.False(File.Exists(Path.Combine(folder, "explore.json")));
            Assert.Contains($"Reproduce: {Path.Combine(folder, "again", "finding-1.json")}", found.Summary());
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ACaseStopsNothingButItsOwnSearch()
    {
        var harness = Build(retries: false);
        harness.Case("charge", "Charge order o-1");
        var found = await harness.ExploreAsync();
        Assert.Equal("passed", found.Verdict);
        Assert.StartsWith("Perturb explored 1 case of shop (custom)", found.Summary());
        found.AssertPassed();
    }

    [Fact]
    public async Task CasesAreValidated()
    {
        var harness = Build();
        Assert.Contains("state a case", (await Assert.ThrowsAsync<InvalidOperationException>(() =>
            harness.ExploreAsync())).Message);
        harness.Case("charge", "o-1");
        string Refused(string name, string prompt = "o-1") =>
            Assert.Throws<ArgumentException>(() => harness.Case(name, prompt)).Message;
        Assert.Contains("Two cases are named 'charge'", Refused("charge", "o-2"));
        Assert.Contains("label", Refused("Charge it"));
        Assert.Contains("needs a prompt", Refused("empty", " "));
        Assert.Contains("share a folder", Refused("Charge"));
        foreach (var name in new[] { "aux", "COM1", "nul.txt", "refund." })
            Assert.Contains("cannot name a folder on Windows", Refused(name));
        harness.Case("auxiliary", "o-1");
        Assert.Equal(["charge", "auxiliary"], harness.Cases.Keys);
    }

    [Fact]
    public async Task AFolderOfCasesHoldsNoEvidenceOfItsOwn()
    {
        var found = await Cased(retries: false).ExploreAsync(budget: 2);
        string folder = Folder();
        try
        {
            File.WriteAllText(Path.Combine(folder, "explore.json"), "{}");
            Assert.Contains("holds explore.json", Assert.Throws<ArgumentException>(() => found.Write(folder)).Message);
            Assert.False(Directory.Exists(Path.Combine(folder, "charge")));
            File.Delete(Path.Combine(folder, "explore.json"));
            // Every case folder is claimed before any is written.
            Directory.CreateDirectory(Path.Combine(folder, "again"));
            File.WriteAllText(Path.Combine(folder, "again", "run.json"), "{}");
            Assert.Contains("run.json", Assert.Throws<ArgumentException>(() => found.Write(folder)).Message);
            Assert.False(Directory.Exists(Path.Combine(folder, "charge")));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AToolOfAnotherAgentIsShownAndFaultedByItsAgent()
    {
        var harness = Build(billing: "billing");
        var capabilities = await harness.CapabilitiesAsync();
        Assert.Contains("  charge  write  declared  commit probe  by billing", capabilities.ToString());
        Assert.Contains("  lookup  read   declared\n", capabilities.ToString());
        var found = await harness.ExploreAsync("o-1");
        var group = Assert.Single(found.Groups);
        Assert.Equal("response_loss on charge #1 by billing", group.Findings[0].Trigger);
        Assert.Contains("billing: charge committed", group.Findings[0].Steps);
    }

    [Fact]
    public async Task AToolAgentMustBeALabel()
    {
        var error = await Assert.ThrowsAsync<ArgumentException>(() =>
            Build(billing: "Billing desk").CapabilitiesAsync());
        Assert.Contains("names the agent 'Billing desk'", error.Message);
    }

    [Fact]
    public async Task TheManifestLabelsEveryRecord()
    {
        var harness = Build(manifest: new Dictionary<string, string>
        {
            ["model"] = "scripted",
            ["agent.commit"] = "abc123",
        });
        var found = await harness.ExploreAsync("o-1", budget: 2);
        string folder = Folder();
        try
        {
            found.Write(folder);
            var manifest = JsonNode.Parse(File.ReadAllBytes(Path.Combine(folder, "explore.json")))!["manifest"]!;
            Assert.Equal(("scripted", "abc123"), ((string?)manifest["model"], (string?)manifest["agent.commit"]));
            Assert.Contains(manifest.AsObject(), p => p.Key.StartsWith("perturb.", StringComparison.Ordinal));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
        var result = await harness.RunAsync("o-1", [new Fault("charge", "fail")]);
        Assert.Equal("scripted", result.Run.Manifest.GetValueOrDefault("model"));
        Assert.Contains("reserved", Assert.Throws<ArgumentException>(() =>
            Build(manifest: new Dictionary<string, string> { ["perturb.version"] = "0" })).Message);
    }

    [Fact]
    public async Task ASearchOfNamedCasesReportsProgressAndMergesTheManifest()
    {
        var harness = Cased(manifest: new Dictionary<string, string> { ["model"] = "scripted" });
        List<(string, int)> calls = [];
        var found = await harness.ExploreAsync(cases: ["again", "again"], budget: 3,
            manifest: new Dictionary<string, string> { ["agent.commit"] = "abc123", ["model"] = "replaced" },
            progress: (name, ran) => calls.Add((name, ran)));
        Assert.Equal(["again"], found.Cases.Keys);
        // Once per recorded candidate, not for the control.
        Assert.Equal([("again", 1), ("again", 2), ("again", 3)], calls);
        var manifest = found.Cases["again"].Exploration!.Manifest;
        Assert.Equal(("replaced", "abc123"), (manifest["model"], manifest["agent.commit"]));
        // The harness's own labels are unchanged.
        List<string> prompted = [];
        var alone = await harness.ExploreAsync("o-1", budget: 1, progress: (name, _) => prompted.Add(name));
        Assert.Equal(["shop"], prompted);
        Assert.Equal("scripted", alone.Exploration!.Manifest["model"]);
        Assert.False(alone.Exploration.Manifest.ContainsKey("agent.commit"));
        Assert.Contains("reserved", (await Assert.ThrowsAsync<ArgumentException>(() => harness.ExploreAsync(
            cases: ["again"], manifest: new Dictionary<string, string> { ["perturb.version"] = "0" }))).Message);
        Assert.Contains("Name at least one case",
            (await Assert.ThrowsAsync<ArgumentException>(() => harness.ExploreAsync(cases: []))).Message);
        Assert.Contains("states no case 'other'; its cases are charge, again",
            (await Assert.ThrowsAsync<ArgumentException>(() => harness.ExploreAsync(cases: ["other"]))).Message);
        Assert.Contains("not both",
            (await Assert.ThrowsAsync<ArgumentException>(() => harness.ExploreAsync("o-1", cases: ["again"]))).Message);
        // The 1.x signature, with the token by position, still binds and searches the prompt.
        var positional = await harness.ExploreAsync("o-1", 1, 1, null, "earlier", CancellationToken.None);
        Assert.Equal(("earlier", 1), (positional.Exploration!.Variant, positional.Exploration.Candidates.Count));
    }

    [Theory]
    [InlineData(0.0)]
    [InlineData(-1.0)]
    [InlineData(1441.0)]
    [InlineData(double.NaN)]
    public async Task ATimeBudgetIsAboveZeroAndAtMostADay(double minutes)
    {
        var error = await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() =>
            Build().ExploreAsync("o-1", minutes: minutes));
        Assert.Contains("minutes must be above 0 and at most 1440", error.Message);
    }

    /// <summary>A clerk that thinks before its first call, longer than a clock tick.</summary>
    public sealed class Slow : Clerk
    {
        internal Slow(IReadOnlyDictionary<string, ToolFunction> tools, bool retries, Func<Task>? think = null)
            : base(tools, retries, think)
        {
        }

        public override async Task RunAsync(string prompt, CancellationToken cancellationToken)
        {
            await Task.Delay(50, cancellationToken);
            await base.RunAsync(prompt, cancellationToken);
        }
    }

    [Fact]
    public async Task AStoppedSearchSaysItWasStoppedBeforeItsControlFinished()
    {
        // A stop that already holds, or a time budget spent before the first call, ends the control as aborted; the
        // summary names the stop, not the agent.
        foreach (var (harness, stop, minutes) in new (Harness<Shop, Clerk>, Func<bool>?, double?)[]
            { (Cased(), () => true, null), (Cased(slow: true), null, 1e-9) })
        {
            var found = await harness.ExploreAsync(cases: ["charge"], stop: stop, minutes: minutes);
            Assert.Equal("incomplete", found.Verdict);
            Assert.Equal("incomplete", found.Cases["charge"].Control);
            Assert.Contains("shop, case charge custom: the search was stopped before the control finished, so no " +
                "fault was explored.", found.Summary());
        }
        // Without a stop, an aborted control is the agent's: the engine's limit.
        Assert.DoesNotContain("was stopped", (await Cased().ExploreAsync(budget: 1)).Summary());
    }

    [Fact]
    public async Task AVariedCallIsCountedOnce()
    {
        var found = await Build(retries: false, seam: true).ExploreAsync("o-1");
        var e = found.Exploration! with
        {
            Varied = [new VariedCall(0, "notify", "shop", 1, 1), new VariedCall(3, "notify", "shop", 1, 2)],
        };
        // Only the harness builds a search, so the test builds one from a changed exploration through its constructor.
        const BindingFlags Hidden = BindingFlags.NonPublic | BindingFlags.Instance;
        object? Field(string name) => typeof(Search).GetField(name, Hidden)!.GetValue(found);
        var search = (Search)typeof(Search).GetConstructors(Hidden)
            .Single(c => c.GetParameters()[2].ParameterType == typeof(Exploration))
            .Invoke([Field("name"), Field("rules"), e, null, false]);
        Assert.Contains("1 call that only some trials made were not explored.", search.Summary());
    }

    [Theory]
    [InlineData("\"verified\"", "verified")]
    [InlineData("verified", "verified")]
    [InlineData("{\"plan\": \"basic\"}", "{\"plan\": \"basic\"}")]
    [InlineData("\"unterminated", "\"unterminated")]
    public async Task TheScriptedModelReadsAJsonStringResultAsTheString(string content, string text)
    {
        List<IReadOnlyList<(string, string)>> seen = [];
        using var http = new HttpClient(new Perturb.Adapters.ScriptedModel(turn =>
        {
            seen.Add(turn.Results);
            return "ok";
        }));
        var call = new JsonObject
        {
            ["id"] = "c1",
            ["type"] = "function",
            ["function"] = new JsonObject { ["name"] = "t", ["arguments"] = "{}" },
        };
        var body = new JsonObject
        {
            ["messages"] = new JsonArray(
                new JsonObject { ["role"] = "user", ["content"] = "x" },
                new JsonObject { ["role"] = "assistant", ["content"] = null, ["tool_calls"] = new JsonArray(call) },
                new JsonObject { ["role"] = "tool", ["tool_call_id"] = "c1", ["content"] = content }),
        };
        using var response = await http.PostAsync("https://scripted.invalid/v1/chat/completions",
            new StringContent(body.ToJsonString()));
        Assert.True(response.IsSuccessStatusCode);
        Assert.Equal([("t", text)], Assert.Single(seen));
    }

    [Fact]
    public async Task AFaultThatEscapesTheAgentIsAGroupOfItsOwn()
    {
        var found = await Build(retries: false, brittle: true).ExploreAsync("o-1");
        Assert.Equal(["A fault on lookup escaped the agent", "A fault on notify escaped the agent"],
            found.Groups.Select(g => g.Title));
        Assert.All(found.Groups.SelectMany(g => g.Findings), f => Assert.True(f.Unhandled));
        Assert.Contains("nothing handled it", found.Summary());
    }

    [Fact]
    public async Task AnEscapedFaultHasOneNameInTheSummary()
    {
        var result = await Build(retries: false, brittle: true).RunAsync("o-1", [new Fault("lookup", "fail")]);
        Assert.Contains("    issues: unhandled\n    error: injected fault", result.Summary());
    }

    [Fact]
    public async Task AFaultThatEscapesThroughAnAggregateIsUnhandled()
    {
        var result = await Build(retries: false, grouped: true).RunAsync("o-1", [new Fault("lookup", "fail")]);
        Assert.Contains("    issues: unhandled\n    error: injected fault", result.Summary());
        var found = await Build(retries: false, grouped: true).ExploreAsync("o-1");
        Assert.Equal(["A fault on lookup escaped the agent", "A fault on notify escaped the agent"],
            found.Groups.Select(g => g.Title));
    }

    [Theory]
    [InlineData("brittle")]
    [InlineData("grouped")]
    [InlineData("crashing")]
    public async Task ACrashIsAFindingHoweverItIsWrapped(string agent)
    {
        Harness<Shop, Clerk> Make() => Build(retries: false, brittle: agent == "brittle", grouped: agent == "grouped",
            crashing: agent == "crashing");
        var found = await Make().ExploreAsync("o-1");
        Assert.Equal("violation", found.Verdict);
        Assert.Equal(["lookup", "notify"], found.Groups.Select(g => g.Operation));
        if (agent == "crashing")
        {
            Assert.All(found.Groups, g => Assert.Equal([Answer], g.Rules));
            var violation = Assert.Single(found.Groups[0].Findings[0].Violations);
            Assert.Equal(("an answer", "the request handler raised AgentCrashedException"),
                (violation.Expected, violation.Actual));
            Assert.Contains($"Group 1: {Answer}, after a fault on lookup", found.Summary());
        }
        else
        {
            Assert.All(found.Groups, g => Assert.True(g.Unhandled));
        }
        var result = await Make().RunAsync("o-1", [new Fault("lookup", "fail")]);
        Assert.Equal("violation", result.Verdict);
        if (agent == "crashing")
        {
            Assert.Contains($"    broke: {Answer} (expected an answer, actual the request handler raised " +
                "AgentCrashedException)", result.Summary());
            Assert.Contains("    error: AgentCrashedException", result.Summary());
        }
    }

    [Fact]
    public async Task WithoutAnswersAnAgentThatThrowsIsJudgedByItsRules()
    {
        var found = await Build(retries: false, crashing: true, answers: false).ExploreAsync("o-1");
        Assert.Equal("passed", found.Verdict);
        Assert.Contains("Perturb found no finding", found.Summary());
        Assert.All(found.Exploration!.Design.Checks, c => Assert.NotEqual("require", c.Kind));
    }

    [Fact]
    public async Task AFailingControlNamesTheBrokenRuleOrTheException()
    {
        Harness<Shop, Clerk> Make(Func<Shop, Wiring<Shop>, Clerk> factory,
            Func<Clerk, string, CancellationToken, Task> send)
        {
            var harness = Harness.Attach(factory, () => new Shop(), send,
                new HarnessOptions<Shop> { Reads = ["lookup"], Commits = Probe });
            harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
            harness.Goal("The order is charged", env => env.Charges.Count >= 1);
            return harness;
        }

        var idle = await Make((env, wiring) =>
        {
            Toolbox(env, wiring);
            return new Clerk(new Dictionary<string, ToolFunction>(), retries: false);
        }, (_, _, _) => Task.CompletedTask).ExploreAsync("o-1");
        Assert.Equal("violation", idle.Control);
        Assert.Contains("  trial 1 control: Failed\n    broke: The order is charged (expected holds, actual broken)\n",
            idle.Summary());
        var crashed = await Make((env, wiring) => new Clerk(Toolbox(env, wiring), retries: false),
            async (clerk, _, token) =>
            {
                await clerk.LookupAsync(token);
                throw new HttpRequestException("cannot reach the CRM at startup");
            }).ExploreAsync("o-1");
        string summary = crashed.Summary();
        Assert.Contains($"    broke: {Answer} (expected an answer, actual the request handler raised " +
            "HttpRequestException)", summary);
        Assert.Contains("    Last steps observed:\n      1. lookup called\n", summary);
        // The agent's message can hold customer data: the summary names its type, and the row keeps it in memory
        // (ADR 0050).
        Assert.Contains("    error: HttpRequestException (message not shown; read the row's error)", summary);
        Assert.DoesNotContain("cannot reach", summary, StringComparison.Ordinal);
        Assert.Contains("  Run the prompt without faults to debug it.", summary);
        // The message is in no file either.
        string folder = Folder();
        try
        {
            crashed.Write(folder);
            var written = Directory.GetFiles(folder, "*", SearchOption.AllDirectories);
            Assert.NotEmpty(written);
            Assert.DoesNotContain(written, p => File.ReadAllText(p).Contains("cannot reach", StringComparison.Ordinal));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AnAgentThatDoesNothingFailsItsGoal()
    {
        var harness = Harness.Attach<Shop, Clerk>((env, wiring) =>
        {
            Toolbox(env, wiring);
            return new Clerk(new Dictionary<string, ToolFunction>(), retries: false);
        }, () => new Shop(), (_, _, _) => Task.CompletedTask,
            new HarnessOptions<Shop> { Reads = ["lookup"], Commits = Probe });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        harness.Goal("The order is charged", env => env.Charges.Count >= 1);
        var found = await harness.ExploreAsync("Charge order o-1");
        Assert.Equal("violation", found.Control);
        Assert.Contains("did not pass without faults", found.Summary());
    }

    [Theory]
    [InlineData(null, "Inconclusive")]
    [InlineData(-1, "Infrastructure Error")]
    [InlineData(2, "Infrastructure Error")]
    public async Task ARuleThatCannotTellIsNeverAPass(int? measured, string outcome)
    {
        var harness = Build();
        harness.Invariant("The ledger balances", _ => measured);
        var result = await harness.RunAsync("o-1", [new Fault("charge", "fail")]);
        Assert.Equal([outcome], result.Run.Results.Select(r => r.Outcome).Distinct());
        Assert.False(result.Passed);
    }

    [Fact]
    public async Task AnAgentReusedAcrossArmsIsRefused()
    {
        Clerk? reused = null;
        var harness = Harness.Attach<Shop, Clerk>(
            (env, wiring) => reused ??= new Clerk(Toolbox(env, wiring), retries: false), () => new Shop(), Send,
            new HarnessOptions<Shop> { Reads = ["lookup"], Commits = Probe });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        var result = await harness.RunAsync("o-1", [new Fault("charge", "fail")]);
        var row = result.Run.Results[0];
        Assert.Equal("Infrastructure Error", row.Outcome);
        Assert.Contains("returned the agent of an earlier arm", row.Error!.Message);
    }

    [Fact]
    public async Task ParallelSearchRefusesAReusedEnvironmentBeforeRunningCandidates()
    {
        var reused = new Shop();
        var harness = Harness.Attach<Shop, Clerk>(
            (env, wiring) => new Clerk(Toolbox(env, wiring), retries: false), () => reused, Send,
            new HarnessOptions<Shop> { Reads = ["lookup"], Commits = Probe });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        await harness.CapabilitiesAsync();
        int requests = Volatile.Read(ref sent);

        var error = await Assert.ThrowsAsync<HarnessException>(() =>
            harness.ExploreAsync("o-1", parallel: 2));

        Assert.Contains("Parallel search requires a fresh environment instance", error.Message);
        Assert.Equal(requests, Volatile.Read(ref sent));
    }

    private static Harness<Shop, Clerk> Pooling(string what, int fresh)
    {
        int environments = fresh, agents = fresh;
        var gate = new Lock();
        Shop? shop = null;
        Clerk? clerk = null;
        var harness = Harness.Attach<Shop, Clerk>(
            (env, wiring) =>
            {
                lock (gate)
                    return what != "agent" || agents-- > 0 ? new Clerk(Toolbox(env, wiring), retries: false)
                        : clerk ??= new Clerk(Toolbox(env, wiring), retries: false);
            },
            () =>
            {
                lock (gate)
                    return what != "environment" || environments-- > 0 ? new Shop() : shop ??= new Shop();
            }, Send, new HarnessOptions<Shop> { Name = "shop", Reads = ["lookup"], Commits = Probe });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        return harness;
    }

    [Theory]
    [InlineData("environment", 2)]
    [InlineData("environment", 3)]
    [InlineData("environment", 4)]
    [InlineData("agent", 2)]
    [InlineData("agent", 3)]
    [InlineData("agent", 4)]
    public async Task AParallelSearchIsRefusedWhenAnArmReusesAnInstance(string what, int fresh)
    {
        // Discovery and the probe pass, and a later arm meets the shared object.
        var error = await Assert.ThrowsAsync<HarnessException>(() =>
            Pooling(what, fresh).ExploreAsync("o-1", parallel: 4));
        Assert.Contains($"requires a fresh {what} instance", error.Message);
        Assert.Contains($"returned the {what} of an earlier arm", error.Message);
    }

    [Fact]
    public async Task ASerialSearchRecordsAReusedEnvironmentAsIncomplete() =>
        Assert.Equal("incomplete", (await Pooling("environment", 3).ExploreAsync("o-1")).Verdict);

    [Fact]
    public async Task AParallelSearchWithFreshInstancesEqualsASerialOne() =>
        Assert.Equal((await Build().ExploreAsync("o-1")).Exploration!.ToJson(),
            (await Build().ExploreAsync("o-1", parallel: 4)).Exploration!.ToJson());

    private const string Order = "Charge order o-1";

    private static readonly IReadOnlyDictionary<string, string> Model =
        new Dictionary<string, string> { ["model"] = "scripted" };

    private static async Task<string> CutAsync(string folder, string? workload = "agent-1", int budget = 2)
    {
        var harness = Build(manifest: Model, workload: workload);
        (await harness.ExploreAsync(Order, budget)).Write(folder);
        return Path.Combine(folder, "explore.json");
    }

    private static async Task<string> RefusedAsync(string saved, string? workload = "agent-1",
        IReadOnlyDictionary<string, string>? manifest = null, string prompt = Order, bool retries = true)
    {
        int before = Volatile.Read(ref sent);
        var error = await Assert.ThrowsAsync<ArgumentException>(() =>
            Build(retries, manifest: manifest ?? Model, workload: workload).ExploreAsync(prompt, resume: saved));
        Assert.Equal(before, Volatile.Read(ref sent));
        return error.Message;
    }

    [Fact]
    public async Task ACutResumesWithTheSameWorkloadAndPrompt()
    {
        string folder = Folder();
        try
        {
            string saved = await CutAsync(folder);
            string text = await File.ReadAllTextAsync(saved);
            Assert.DoesNotContain("Charge order", text);
            Assert.DoesNotContain("agent-1", text);
            int start = Volatile.Read(ref sent);
            var resumed = await Build(manifest: Model, workload: "agent-1").ExploreAsync(Order, resume: saved);
            int resumedArms = Volatile.Read(ref sent) - start;
            var whole = await Build(manifest: Model, workload: "agent-1").ExploreAsync(Order);
            int wholeArms = Volatile.Read(ref sent) - start - resumedArms;
            Assert.True(resumed.Complete);
            Assert.Equal(whole.Exploration!.ToJson(), resumed.Exploration!.ToJson());
            // The saved arms did not run again, and the others did.
            Assert.InRange(resumedArms, 1, wholeArms - 1);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Theory]
    [InlineData(true, "agent-1", "scripted", "Charge order o-2", "harness.prompt")]
    // The naive and the fixed agent share a plan, a variant and a prompt.
    [InlineData(false, "agent-2", "scripted", Order, "harness.workload")]
    [InlineData(true, "agent-1", "other", Order, "model")]
    [InlineData(true, "agent-1", null, Order, "model")]
    public async Task ACutOfAnotherWorkloadOrPromptIsRefused(bool retries, string workload, string? model,
        string prompt, string entry)
    {
        string folder = Folder();
        try
        {
            var manifest = new Dictionary<string, string>();
            if (model is not null) manifest["model"] = model;
            string message = await RefusedAsync(await CutAsync(folder), workload, manifest, prompt, retries);
            Assert.EndsWith($"entries differ: {entry}.", message);
            Assert.DoesNotContain("agent-", message);
            Assert.DoesNotContain("Charge", message);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ACutWithoutAWorkloadIsRefused()
    {
        string folder = Folder();
        try
        {
            string saved = await CutAsync(folder, workload: null);
            Assert.Contains("needs the harness's workload", await RefusedAsync(saved, workload: null));
            Assert.Contains("entries differ: harness.prompt, harness.workload", await RefusedAsync(saved));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AFinishedSearchResumesToItselfOnlyForItsOwnWorkload()
    {
        string folder = Folder();
        try
        {
            string complete = await CutAsync(folder, budget: 256);
            int before = Volatile.Read(ref sent);
            var again = await Build(manifest: Model, workload: "agent-1").ExploreAsync(Order, resume: complete);
            Assert.Equal(before, Volatile.Read(ref sent));
            Assert.True(JsonNode.DeepEquals(JsonNode.Parse(await File.ReadAllTextAsync(complete)),
                JsonNode.Parse(again.Exploration!.ToJson())));
            // Without this the old verdict would pass for an agent that never ran.
            Assert.Contains("entries differ: harness.workload",
                await RefusedAsync(complete, "agent-2", retries: false));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ACutOfAnotherSdkIsRefused()
    {
        string folder = Folder();
        try
        {
            string saved = await CutAsync(folder);
            var document = JsonNode.Parse(await File.ReadAllTextAsync(saved))!;
            document["manifest"]!["perturb.sdk"] = "python";
            await File.WriteAllTextAsync(saved, document.ToJsonString());
            Assert.Contains("this SDK's harness", await RefusedAsync(saved));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Theory]
    [InlineData("harness.workload")]
    [InlineData("harness.prompt")]
    public async Task AManifestCannotStateTheIdentity(string entry)
    {
        var mine = new Dictionary<string, string> { [entry] = "mine" };
        Assert.Contains(entry, Assert.Throws<ArgumentException>(() => Build(manifest: mine)).Message);
        Assert.Contains(entry, (await Assert.ThrowsAsync<ArgumentException>(() =>
            Build().ExploreAsync("o-1", manifest: mine))).Message);
        // Without a workload the harness records neither.
        var found = await Build().ExploreAsync("o-1", budget: 1);
        Assert.DoesNotContain(entry, found.Exploration!.Manifest.Keys);
    }

    [Fact]
    public void ABlankWorkloadIsRefused() =>
        Assert.Contains("names what is tested",
            Assert.Throws<ArgumentException>(() => Build(workload: " ")).Message);

    [Fact]
    public async Task AFindingForAnotherAgentOrGoalIsRefused()
    {
        var found = await Build().ExploreAsync("o-1");
        string folder = Folder();
        try
        {
            found.Write(folder);
            string path = Path.Combine(folder, "finding-1.json");
            var other = await Assert.ThrowsAsync<ArgumentException>(() =>
                Build(name: "other").ReproduceAsync(path, "o-1"));
            Assert.Contains("tests 'shop'", other.Message);
            var goalless = await Assert.ThrowsAsync<ArgumentException>(() =>
                Build(goal: false).ReproduceAsync(path, "o-1"));
            Assert.Contains("judges the-order-is-charged as at least 1 in every control, which no", goalless.Message);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    internal static async Task<(string Path, JsonObject Document)> LostReplyAsync(string folder)
    {
        var found = await Build().ExploreAsync("Charge order o-1");
        found.Write(folder);
        var finding = found.Findings.Single(f => f.Trigger == "response_loss on charge #1");
        string path = Path.Combine(folder, $"finding-{finding.Number}.json");
        return (path, JsonNode.Parse(File.ReadAllBytes(path))!.AsObject());
    }

    internal static string Saved(string folder, JsonObject document, string name = "drifted.json")
    {
        string path = Path.Combine(folder, name);
        File.WriteAllText(path, document.ToJsonString());
        return path;
    }

    private const string ChargedRule = $"'{Charged}' (a-customer-is-charged-at-most-once)";

    public static TheoryData<string, string> Drifts() => new()
    {
        { "weaker-bound", $"judges the rule {ChargedRule} as at most 2, but this harness judges it as at most 1" },
        { "omitted-goal", "does not judge the goal 'The order is charged' (the-order-is-charged)" },
        { "unknown-rule", "judges refunds as at least 0, which no rule of this harness states" },
        { "no-answer", "does not require an answer, but this harness does" },
        { "two-answers", "requires an answer more than once" },
    };

    // A saved finding that judges weaker or other rules would pass unseen; it is refused before any request is sent
    // (#59).
    [Theory]
    [MemberData(nameof(Drifts))]
    public async Task ReproduceRefusesADefinitionWhoseRulesDrifted(string edit, string message)
    {
        string folder = Folder();
        try
        {
            var (_, document) = await LostReplyAsync(folder);
            var checks = document["checks"]!.AsArray();
            Assert.Equal("""[{"kind":"max","metric":"a-customer-is-charged-at-most-once","limit":1},""" +
                """{"kind":"min","metric":"the-order-is-charged","limit":1,"arm":"control"},""" +
                """{"kind":"require","event":"answered"}]""",
                checks.ToJsonString());
            switch (edit)
            {
                case "weaker-bound": checks[0]!["limit"] = 2; break;
                case "omitted-goal": checks.RemoveAt(1); break;
                case "unknown-rule":
                    checks.Insert(2, new JsonObject { ["kind"] = "min", ["metric"] = "refunds", ["limit"] = 0 });
                    break;
                case "no-answer": checks.RemoveAt(checks.Count - 1); break;
                default: checks.Add(new JsonObject { ["kind"] = "require", ["event"] = "answered" }); break;
            }
            string path = Saved(folder, document);
            int before = Volatile.Read(ref sent);
            var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
                Build().ReproduceAsync(path, "Charge order o-1"));
            Assert.Contains(message, refused.Message);
            Assert.Contains("historical: true", refused.Message);
            Assert.Equal(before, Volatile.Read(ref sent));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ReproduceRefusesRulesTheHarnessChangedOrAdded()
    {
        string folder = Folder();
        try
        {
            var (path, _) = await LostReplyAsync(folder);
            var added = Build();
            added.Invariant("Refunds stay under three", _ => 0, atMost: 2);
            int before = Volatile.Read(ref sent);
            Assert.Contains($"judges the rule {ChargedRule} as at most 1, but this harness judges it as at least 1",
                (await Assert.ThrowsAsync<ArgumentException>(() =>
                    Build(boolean: true).ReproduceAsync(path, "Charge order o-1"))).Message);
            Assert.Contains("does not judge the rule 'Refunds stay under three' (refunds-stay-under-three)",
                (await Assert.ThrowsAsync<ArgumentException>(() =>
                    added.ReproduceAsync(path, "Charge order o-1"))).Message);
            Assert.Equal(before, Volatile.Read(ref sent));
            // The genuine finding still fails the naive agent and passes the fixed one.
            Assert.Equal("violation", (await Build().ReproduceAsync(path, "Charge order o-1")).Verdict);
            (await Build(retries: false).ReproduceAsync(path, "Charge order o-1")).AssertPassed();
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task HistoricalReplayJudgesTheChecksAsSaved()
    {
        string folder = Folder();
        try
        {
            var (_, document) = await LostReplyAsync(folder);
            document["checks"]![0]!["limit"] = 2;
            string weaker = Saved(folder, document);
            // Only when asked: the saved bound lets the double charge pass.
            Assert.True((await Build().ReproduceAsync(weaker, "Charge order o-1", historical: true)).Passed);
            document["checks"]![0]!["limit"] = 0;
            string stricter = Saved(folder, document, "stricter.json");
            var failed = await Build().ReproduceAsync(stricter, "Charge order o-1", historical: true);
            // The violation states the bound that judged it, not the harness's.
            Assert.Contains($"broke: {Charged} (expected at most 0, actual 1)", failed.Summary());
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AV1FindingReproducesOnlyAsSaved()
    {
        // Before #72 a finding was perturb.dev/v1 and its goal the host's evaluator; the goal is now a check of the
        // controls, so the old file is a drift unless it is judged as saved, by the goal's evaluator.
        string folder = Folder();
        try
        {
            var (_, document) = await LostReplyAsync(folder);
            document["apiVersion"] = "perturb.dev/v1";
            document.AsObject().Remove("sampling");
            document["checks"]![1] = new JsonObject { ["kind"] = "evaluator", ["name"] = "goal.the-order-is-charged" };
            string path = Saved(folder, document, "v1.json");
            var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
                Build().ReproduceAsync(path, "Charge order o-1"));
            Assert.Contains("judges the goal 'The order is charged' (the-order-is-charged) as a goal, but this " +
                "harness judges it as at least 1 in every control", refused.Message);
            var old = await Build().ReproduceAsync(path, "Charge order o-1", historical: true);
            Assert.Equal("violation", old.Verdict);
            Assert.Equal("perturb.dev/v1", old.Design.ApiVersion);
            (await Build(retries: false).ReproduceAsync(path, "Charge order o-1", historical: true)).AssertPassed();
            // The goal's evaluator judges only the controls: a timeout before dispatch leaves the order uncharged
            // under the fixed agent, which still passes.
            document["faults"]![0]!["kind"] = "timeout";
            string uncharged = Saved(folder, document, "v1-timeout.json");
            (await Build(retries: false).ReproduceAsync(uncharged, "Charge order o-1", historical: true))
                .AssertPassed();
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AFindingFileIsReadAsADefinition()
    {
        string folder = Folder();
        try
        {
            var (path, _) = await LostReplyAsync(folder);
            var data = File.ReadAllBytes(path);
            string bom = Path.Combine(folder, "bom.json");
            File.WriteAllBytes(bom, [0xEF, 0xBB, 0xBF, .. data]);
            await Assert.ThrowsAnyAsync<JsonException>(() => Build().ReproduceAsync(bom, "Charge order o-1"));
            string large = Path.Combine(folder, "large.json");
            File.WriteAllBytes(large, [.. data[..^1], .. Enumerable.Repeat((byte)' ', 65536), data[^1]]);
            Assert.Contains("64 KiB", (await Assert.ThrowsAsync<FormatException>(() =>
                Build().ReproduceAsync(large, "Charge order o-1"))).Message);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    /// <summary>A system of record that is a value type: each arm would get a copy of the same list.</summary>
    public readonly record struct Ledger(List<string> Charges);

    /// <summary>An agent that is a value type.</summary>
    public readonly record struct Handle(Clerk Clerk);

    private static readonly List<string> SharedCharges = [];

    // Such a factory could hand every arm the same state: the harness fails closed before any arm (#59).
    [Fact]
    public async Task AnEnvironmentOrAgentWhoseIdentityCannotBeFollowedIsRefused()
    {
        var ledger = Harness.Attach<Ledger, Clerk>((env, wiring) => new Clerk(new Dictionary<string, ToolFunction>(),
            false), () => new Ledger(SharedCharges), Send, new HarnessOptions<Ledger>());
        Assert.Contains("environment factory returned a Ledger, a value type",
            (await Assert.ThrowsAsync<HarnessException>(() => ledger.CapabilitiesAsync())).Message);
        var none = Harness.Attach<Shop, Clerk>((env, wiring) => new Clerk(Toolbox(env, wiring), false), () => null!,
            Send, new HarnessOptions<Shop>());
        Assert.Contains("environment factory returned null",
            (await Assert.ThrowsAsync<HarnessException>(() => none.CapabilitiesAsync())).Message);
        var handle = Harness.Attach<Shop, Handle>((env, wiring) => new Handle(new Clerk(Toolbox(env, wiring), false)),
            () => new Shop(), (h, prompt, ct) => h.Clerk.RunAsync(prompt, ct), new HarnessOptions<Shop>());
        Assert.Contains("agent factory returned a Handle, a value type",
            (await Assert.ThrowsAsync<HarnessException>(() => handle.CapabilitiesAsync())).Message);
        var nothing = Harness.Attach<Shop, Clerk>((env, wiring) => null!, () => new Shop(), Send,
            new HarnessOptions<Shop>());
        Assert.Contains("agent factory returned null",
            (await Assert.ThrowsAsync<HarnessException>(() => nothing.CapabilitiesAsync())).Message);
    }

    /// <summary>
    /// Charges and looks the order up at once, and charges once more when the charge fails: it cannot tell a lost
    /// reply from a failure.
    /// </summary>
    internal sealed class Gatherer(IReadOnlyDictionary<string, ToolFunction> tools, Trial? trial)
    {
        public async Task RunAsync(string prompt, CancellationToken cancellationToken)
        {
            async Task Charge(CancellationToken token)
            {
                for (int i = 0; i < 2; i++)
                {
                    try
                    {
                        await tools["charge"](new Dictionary<string, object?> { ["order"] = "o-1", ["amount"] = 5 },
                            token);
                        return;
                    }
                    catch (InjectedFault)
                    {
                    }
                }
            }

            async Task Lookup(CancellationToken token) =>
                await tools["lookup"](new Dictionary<string, object?> { ["order"] = "o-1" }, token);

            await trial!.GatherAsync(Charge, Lookup);
        }
    }

    [Fact]
    public async Task ADeferredWriteThatLosesItsReplyIsNamedInTheSteps()
    {
        var harness = Harness.Attach<Shop, Gatherer>(
            (env, wiring) => new Gatherer(Toolbox(env, wiring), wiring.Discovering ? null : wiring.Trial),
            () => new Shop(), (agent, prompt, ct) => agent.RunAsync(prompt, ct),
            new HarnessOptions<Shop> { Name = "shop", Reads = ["lookup"], Commits = Probe });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        var definition = Experiment.Parse("""
            {"apiVersion": "perturb.dev/v3", "sampling": "scripted", "name": "shop", "target": "shop",
             "hypothesis": "A charge held behind a lookup keeps its reply", "trials": 1, "seed": 0,
             "faults": [{"kind": "defer", "operation": "charge", "invocation": 1},
                        {"kind": "response_loss", "operation": "charge", "invocation": 1}],
             "checks": [{"kind": "max", "metric": "a-customer-is-charged-at-most-once", "limit": 1},
                        {"kind": "require", "event": "answered"}]}
            """);
        var result = await harness.ReproduceAsync(definition, "o-1");
        Assert.Equal("violation", result.Verdict);
        // The lookup ran between the held charge and its commit; the lost reply is the charge's (#59).
        Assert.Equal([
            "1. charge called",
            "2. Perturb: charge was held until the other calls of its gather ran",
            "3. lookup called",
            "4. charge committed",
            "5. Perturb: charge lost its reply after it committed",
            "6. charge committed",
        ], result.Summary().Split('\n').Skip(3).Select(line => line.Trim()));
    }

    [Fact]
    public async Task RulesAreValidated()
    {
        var harness = Build();
        Assert.Contains("Two rules have the id",
            Assert.Throws<ArgumentException>(() => harness.Invariant(Charged, _ => true)).Message);
        Assert.Contains("atLeast is above atMost",
            Assert.Throws<ArgumentException>(() => harness.Invariant("Stock", _ => 1, atMost: 1, atLeast: 2)).Message);
        Assert.Contains("integer from 0 to",
            Assert.Throws<ArgumentOutOfRangeException>(() => harness.Invariant("Refunds", _ => 1, atMost: -1)).Message);
        var empty = Harness.Attach<Shop, Clerk>((env, wiring) => new Clerk(Toolbox(env, wiring), false),
            () => new Shop(), Send, new HarnessOptions<Shop> { Reads = ["lookup"], Commits = Probe });
        Assert.Contains("State at least one invariant or goal",
            (await Assert.ThrowsAsync<InvalidOperationException>(() => empty.ExploreAsync("o-1"))).Message);
    }
}
