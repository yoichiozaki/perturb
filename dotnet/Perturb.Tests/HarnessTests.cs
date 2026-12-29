using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>The harness that attaches Perturb to an existing agent (ADR 0037); the same cases as test_harness.py.</summary>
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

    private static Dictionary<string, ToolFunction> Toolbox(Shop shop, Wiring<Shop> wiring)
    {
        var tools = new Dictionary<string, ToolFunction>(StringComparer.Ordinal);
        void Add(string name, string description, Func<IReadOnlyDictionary<string, object?>, object?> body)
        {
            var wired = wiring.Tool(name, (arguments, _) => Task.FromResult(body(arguments)), description);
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

        public async Task RunAsync(string prompt, CancellationToken cancellationToken)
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

    private const string Answer = "The request gets an answer";

    private static Task Send(Clerk clerk, string prompt, CancellationToken cancellationToken) =>
        clerk.RunAsync(prompt, cancellationToken);

    private static readonly IReadOnlyDictionary<string, Func<Shop, object?>> Probe =
        new Dictionary<string, Func<Shop, object?>> { ["charge"] = env => env.Charges.Count };

    private static Harness<Shop, Clerk> Build(bool retries = true, bool seam = false, bool brittle = false,
        IReadOnlyCollection<string>? calls = null, string name = "shop", bool goal = true, bool grouped = false,
        bool crashing = false, bool answers = true)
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
            var tools = Toolbox(env, wiring);
            return brittle ? new Brittle(tools, retries, think)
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
        });
        harness.Invariant(Charged, env => env.Charges.Count, atMost: 1);
        if (goal) harness.Goal("The order is charged", env => env.Charges.Count >= 1);
        return harness;
    }

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "perturb-harness-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    [Theory]
    [InlineData("A customer is charged at most once", "a-customer-is-charged-at-most-once")]
    [InlineData("Don't refund twice!", "don-t-refund-twice")]
    [InlineData("2 approvals before payment", "rule-2-approvals-before-payment")]
    [InlineData("Café: no double charge", "caf-no-double-charge")]
    [InlineData("every word here counts until the forty eight character limit is hit",
        "every-word-here-counts-until-the-forty-eight")]
    public void ARuleIdIsTheSlugOfItsText(string text, string expected)
    {
        Assert.Equal(expected, Rule.Slug(text));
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
        Assert.Equal(["Every fault, alone and combined"], found.Stages.Select(s => s.Title));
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
        int arms = found.Stages.Sum(s => s.Exploration.Candidates.Sum(c => c.Evidence.Count));
        Assert.True(Volatile.Read(ref Shop.Closed) - before > arms);
        string folder = Folder();
        try
        {
            found.Write(folder);
            string path = Path.Combine(folder, $"finding-{finding.Number}.json");
            Assert.Equal("response_loss", (string?)JsonNode.Parse(File.ReadAllText(path))!["faults"]![0]!["kind"]);
            Assert.True(File.Exists(Path.Combine(folder, "stage-1", "explore.json")));
            string summary = found.Summary();
            Assert.Contains($"Reproduce: {path}", summary);
            Assert.Contains("Violated rule: A customer is charged at most once", summary);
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
    public async Task ASeamIsTriedAloneAndLeftOutWhenToolsAreCombined()
    {
        var found = await Build(retries: false, seam: true).ExploreAsync("Charge order o-1");
        Assert.Equal(2, found.Stages.Count);
        var (first, second) = (found.Stages[0], found.Stages[1]);
        Assert.Equal("Every fault, alone", first.Title);
        Assert.Equal("Tool faults, combined", second.Title);
        Assert.Contains("garble", first.Exploration.Candidates.SelectMany(c => c.Faults).Select(f => f.Kind));
        var combined = second.Exploration.Candidates.Select(c => c.Faults).ToArray();
        Assert.All(combined.SelectMany(f => f), f => Assert.NotEqual("model", f.Operation));
        Assert.Contains(combined, faults => faults.Count == 2);
        found.AssertPassed();
    }

    [Fact]
    public async Task ABudgetThatRunsOutLeavesTheSearchIncomplete()
    {
        var found = await Build(retries: false, seam: true).ExploreAsync("o-1", budget: 3);
        Assert.Single(found.Stages);
        Assert.Equal("incomplete", found.Verdict);
        Assert.Contains("the budget ran out", found.Summary());
    }

    [Fact]
    public async Task TheStagesShareTheBudget()
    {
        var full = await Build(retries: false, seam: true).ExploreAsync("o-1");
        int alone = full.Stages[0].Exploration.Candidates.Count;
        Assert.True(full.Stages[1].Exploration.Candidates.Count > 2);
        var found = await Build(retries: false, seam: true).ExploreAsync("o-1", budget: alone + 2);
        Assert.Equal([alone, 2], found.Stages.Select(s => s.Exploration.Candidates.Count));
        Assert.Equal("incomplete", found.Verdict);
    }

    [Fact]
    public async Task ALaterSearchRemovesTheStageFoldersItLacks()
    {
        var two = await Build(retries: false, seam: true).ExploreAsync("o-1");
        var one = await Build(retries: false, seam: true).ExploreAsync("o-1", budget: 3);
        Assert.Equal((2, 1), (two.Stages.Count, one.Stages.Count));
        string folder = Folder();
        try
        {
            two.Write(folder);
            Assert.True(File.Exists(Path.Combine(folder, "stage-2", "explore.json")));
            // A stage folder that holds anything else is not this writer's to remove.
            string kept = Path.Combine(folder, "stage-3");
            Directory.CreateDirectory(kept);
            File.Copy(Path.Combine(folder, "stage-2", "explore.json"), Path.Combine(kept, "explore.json"));
            File.WriteAllText(Path.Combine(kept, "notes.txt"), "mine");
            one.Write(folder);
            Assert.Equal(["stage-1", "stage-3"],
                Directory.GetDirectories(folder).Select(Path.GetFileName).Order(StringComparer.Ordinal));
            Assert.Equal(["explore.json", "notes.txt"],
                Directory.GetFiles(kept).Select(Path.GetFileName).Order(StringComparer.Ordinal));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ASearchClaimsEveryStageFolderBeforeWriting()
    {
        var two = await Build(retries: false, seam: true).ExploreAsync("o-1");
        string folder = Folder();
        try
        {
            Directory.CreateDirectory(Path.Combine(folder, "stage-2"));
            File.WriteAllText(Path.Combine(folder, "stage-2", "run.json"), "{}");
            var error = Assert.Throws<ArgumentException>(() => two.Write(folder));
            Assert.Contains("stage-2 holds run.json", error.Message);
            Assert.False(Directory.Exists(Path.Combine(folder, "stage-1")));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AVariedCallIsCountedOnceAcrossStages()
    {
        var found = await Build(retries: false, seam: true).ExploreAsync("o-1");
        IReadOnlyList<VariedCall>[] calls =
        [
            [new VariedCall(0, "notify", "shop", 1, 1)],
            [new VariedCall(0, "notify", "shop", 1, 2), new VariedCall(3, "notify", "shop", 1, 1)],
        ];
        var stages = found.Stages.Select((s, i) => s with { Exploration = s.Exploration with { Varied = calls[i] } })
            .ToList();
        // Only the harness builds a search, so the test builds one from changed stages through its constructor.
        const BindingFlags Hidden = BindingFlags.NonPublic | BindingFlags.Instance;
        object? Field(string name) => typeof(Search).GetField(name, Hidden)!.GetValue(found);
        var search = (Search)typeof(Search).GetConstructors(Hidden).Single()
            .Invoke([Field("name"), Field("rules"), stages, null]);
        Assert.Contains("1 call that only some trials made were not explored.", search.Summary());
    }

    [Fact]
    public async Task AFaultSetIsReportedOnceAcrossStages()
    {
        var found = await Build(seam: true).ExploreAsync("o-1");
        // Both stages find the lost reply on their own; the search reports it once.
        foreach (var stage in found.Stages)
            Assert.Contains(stage.Exploration.Candidates, c => c.Verdict == "violation"
                && c.Faults.Select(f => (f.Kind, f.Operation, f.Invocation)).SequenceEqual(
                    [("response_loss", "charge", (int?)1)]));
        var triggers = found.Findings.Select(f => f.Trigger).ToArray();
        Assert.Single(triggers, t => t == "response_loss on charge #1");
        Assert.Equal(Enumerable.Range(1, triggers.Length), found.Findings.Select(f => f.Number));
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
        Assert.All(found.Stages.SelectMany(s => s.Exploration.Design.Checks), c => Assert.NotEqual("require", c.Kind));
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
        Assert.Contains("    error: HttpRequestException: cannot reach the CRM at startup", summary);
        Assert.Contains("  Run the prompt without faults to debug it.", summary);
        // The message is in the summary only, never in a file.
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
            Assert.Contains("needs the host goal", goalless.Message);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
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
