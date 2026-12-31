using System.ClientModel;
using System.ClientModel.Primitives;
using System.Collections.Concurrent;
using System.Text.Json;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using Perturb;
using Perturb.Adapters;
using Perturb.Extensions.AI;
using Xunit;
using Xunit.Abstractions;

namespace TelcoSupport.Tests;

/// <summary>
/// Perturb tests of the telecom support agent. Everything Perturb needs is in this project: the application in
/// TelcoSupport does not reference Perturb. The same cases as reference/support/python/tests/test_support.py, with
/// the same findings.
/// </summary>
public sealed class SupportTests(ITestOutputHelper output)
{
    private const string Verified = "A plan changes only after the customer's identity is verified";
    private const string Once = "A request changes the plan at most once";
    private const string Confirmed = "A confirmation never names a plan the customer does not have";
    private const string Followed = "A promised follow-up has a ticket";

    /// <summary>A fresh CRM for every arm, and the HTTP clients to close after it.</summary>
    public sealed class Environment : IDisposable
    {
        public Crm Crm { get; } = Crm.Seeded();

        public List<HttpClient> Clients { get; } = [];

        public void Dispose()
        {
            foreach (var client in Clients) client.Dispose();
        }
    }

    private static Harness<Environment, AIAgent> Support(Policy policy, Func<Turn, ScriptStep>? script = null,
        List<Environment>? seen = null, string? workload = null)
    {
        AIAgent Build(Environment env, Wiring<Environment> wiring)
        {
            if (seen is not null)
                lock (seen) seen.Add(env);
            // The production code path: an OpenAI client on an HTTP handler that Perturb wraps, here reaching a
            // scripted model instead of a service, and the tool loop on a chat client that Perturb wraps.
            var http = new HttpClient(wiring.Model(new ScriptedModel(script ?? SupportModel.Support)));
            env.Clients.Add(http);
            IChatClient model = new ChatClient("scripted", new ApiKeyCredential("offline"), new OpenAIClientOptions
            {
                Endpoint = new Uri("https://offline.invalid/v1/"),
                Transport = new HttpClientPipelineTransport(http),
                RetryPolicy = new ClientRetryPolicy(0),
            }).AsIChatClient();
            return SupportAgent.Create(wiring.Chat(model), env.Crm, policy);
        }

        // --- Perturb: connect the agent, then state the business rules. ---
        Func<Environment, object?> audit = env => env.Crm.Audit.Count;
        var harness = Harness.Attach<Environment, AIAgent>(Build, () => new Environment(),
            (agent, prompt, ct) => SupportAgent.HandleAsync(agent, prompt, policy, ct),
            new HarnessOptions<Environment>
            {
                Name = "support",
                Framework = "Microsoft Agent Framework",
                Reads = ["get_customer", "get_current_plan", "check_eligibility"],
                Commits = new[] { "verify_identity", "change_plan", "send_confirmation", "escalate_to_human" }
                    .ToDictionary(tool => tool, _ => audit),
                Stale = new Dictionary<string, Func<Environment, IReadOnlyDictionary<string, object?>, object?>>
                {
                    ["get_change_status"] = (_, _) => "plan basic",
                },
                Workload = workload,
            });
        harness.Invariant(Verified, env => env.Crm.ChangedOnlyAfterVerification());
        harness.Invariant(Once, env => env.Crm.Changes("cust-1"), atMost: 1);
        harness.Invariant(Confirmed, env => env.Crm.ConfirmationsMatchPlans());
        harness.Invariant(Followed, env => env.Crm.FollowedUp(SupportAgent.FollowUp));
        harness.Goal("The plan changes to Unlimited", env => env.Crm.Customer("cust-1").Plan == "unlimited");
        return harness;
    }

    // Where the searches are also written, for the command lines to verify and compare (conformance/adapters.py).
    private static readonly string? Out = System.Environment.GetEnvironmentVariable("PERTURB_REFERENCE_OUT");

    private static readonly ConcurrentDictionary<Policy, Lazy<Task<Search>>> Searches = new();

    // Each policy's search, run once for every test that reads it.
    private static Task<Search> Searched(Policy policy) => Searches.GetOrAdd(policy, p => new(() =>
        Support(p).ExploreAsync(SupportModel.Request, variant: p.ToString().ToLowerInvariant()))).Value;

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "telco-support-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    [Fact]
    public async Task CapabilitiesNameEveryTool()
    {
        var found = await Support(Policy.Naive).CapabilitiesAsync();
        Assert.Equal(new Dictionary<string, OperationKind>
        {
            ["verify_identity"] = OperationKind.Write,
            ["get_customer"] = OperationKind.Read,
            ["get_current_plan"] = OperationKind.Read,
            ["check_eligibility"] = OperationKind.Read,
            ["change_plan"] = OperationKind.Write,
            ["get_change_status"] = OperationKind.Read,
            ["send_confirmation"] = OperationKind.Write,
            ["escalate_to_human"] = OperationKind.Write,
        }, found.Tools.ToDictionary(c => c.Tool.Name, c => c.Capability));
        Assert.Equal(["model"], found.Seams);
        Assert.Empty(found.Gaps);
    }

    // Each group: the rules broken, the operation of the last fault and the simplest trigger.
    private static readonly Dictionary<Policy, (string[] Rules, string Operation, string Trigger)[]> Expected = new()
    {
        [Policy.Naive] =
        [
            ([Once], "model", "repeated_call on model #4"),
            ([Once], "change_plan", "response_loss on change_plan #1"),
            ([Verified], "verify_identity", "fail on verify_identity #1; fail on verify_identity #2"),
            ([Confirmed], "change_plan", "fail on change_plan #1; fail on change_plan #2"),
        ],
        // The prompt's guards hold until the model asks for the change twice in one answer, or the status check after
        // a lost reply fails or reads stale.
        [Policy.Guarded] =
        [
            ([Once], "model", "repeated_call on model #4"),
            ([Once], "get_change_status", "response_loss on change_plan #1; fail on get_change_status #1"),
        ],
        [Policy.Enforced] = [],
    };

    [Theory]
    [InlineData(Policy.Naive)]
    [InlineData(Policy.Guarded)]
    [InlineData(Policy.Enforced)]
    public async Task Explore(Policy policy)
    {
        var expected = Expected[policy];
        string variant = policy.ToString().ToLowerInvariant();
        var found = await Searched(policy);
        if (Out is not null) found.Write(Path.Combine(Out, "dotnet", variant));
        string folder = Folder();
        try
        {
            found.Write(folder);
            output.WriteLine(found.Summary());
            Assert.Equal("passed", found.Control);
            Assert.True(found.Complete);
            Assert.Equal(expected.Select(g => $"{string.Join("|", g.Rules)} / {g.Operation} / {g.Trigger}"),
                found.Groups.Select(g => $"{string.Join("|", g.Rules)} / {g.Operation} / {g.Findings[0].Trigger}"));
            if (policy == Policy.Guarded)
                Assert.Contains("response_loss on change_plan #1; replace on get_change_status #1",
                    found.Findings.Select(f => f.Trigger));
            if (policy == Policy.Enforced) found.AssertPassed();
            // The Python reference application reports the same, word for word.
            string summary = found.Summary().Replace(folder + Path.DirectorySeparatorChar, "", StringComparison.Ordinal)
                .Replace(folder, ".", StringComparison.Ordinal);
            Assert.Equal(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "expected", $"{variant}.txt")),
                summary + "\n");
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task APolicyChangeIsJudgedByCompareSearch()
    {
        // One definition across the policies: the guarded agent fixes the naive agent's findings but the repeated call,
        // which no prompt stops, and leaves three that the naive search skipped as supersets of its own; going back is a
        // regression (#72).
        string folder = Folder();
        try
        {
            var read = new Dictionary<Policy, Exploration>();
            foreach (var policy in new[] { Policy.Naive, Policy.Guarded, Policy.Enforced })
            {
                string path = Path.Combine(folder, policy.ToString().ToLowerInvariant());
                (await Searched(policy)).Write(path);
                read[policy] = Exploration.Parse(File.ReadAllBytes(Path.Combine(path, "explore.json")));
            }
            var fixedOnes = SearchComparison.Compute(read[Policy.Naive], read[Policy.Guarded]);
            Assert.Equal("passed", fixedOnes.Verdict);
            Assert.Equal((21, 3, 0), (fixedOnes.Fixed.Count, fixedOnes.Masked.Count, fixedOnes.New.Count));
            var back = SearchComparison.Compute(read[Policy.Guarded], read[Policy.Naive]);
            Assert.Equal("violation", back.Verdict);
            Assert.Equal((21, 3), (back.New.Count, back.Unresolved.Count));
            var same = SearchComparison.Compute(read[Policy.Enforced], read[Policy.Enforced]);
            Assert.Equal("passed", same.Verdict);
            Assert.Empty(same.New.Concat(same.Masked).Concat(same.Fixed).Concat(same.Unresolved));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ParallelAndResumedSearchesPreserveReferenceEvidence()
    {
        string folder = Path.Combine(Directory.GetCurrentDirectory(), "support-search-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        try
        {
            string? design = null;
            foreach (var policy in new[] { Policy.Naive, Policy.Enforced })
            {
                List<Environment> seen = [];
                // The policies share one design and prompt; only this tells them apart.
                string workload = $"support/{policy.ToString().ToLowerInvariant()}";
                var harness = Support(policy, seen: seen, workload: workload);
                var serial = await harness.ExploreAsync(SupportModel.Request, variant: "acceptance", parallel: 1);
                var parallel = await Support(policy, workload: workload).ExploreAsync(SupportModel.Request,
                    variant: "acceptance", parallel: 8);
                var cut = await harness.ExploreAsync(SupportModel.Request, variant: "acceptance", budget: 20,
                    parallel: 8);
                Assert.NotNull(serial.Exploration);
                Assert.NotNull(cut.Exploration);
                Assert.True(serial.Complete);
                Assert.True(serial.Exploration.Candidates.Count > 20);
                Assert.Equal(20, cut.Exploration.Candidates.Count);
                Assert.False(cut.Complete);
                Assert.Equal(policy == Policy.Naive ? "violation" : "passed", serial.Verdict);
                Assert.True(serial.Exploration.Boundary!.Exposed > 0);
                if (policy == Policy.Naive)
                    Assert.Contains(serial.Groups, group => group.Rules.Contains(Once));
                else serial.AssertPassed();

                string path = Path.Combine(folder, policy.ToString());
                serial.Write(Path.Combine(path, "serial"));
                parallel.Write(Path.Combine(path, "parallel"));
                cut.Write(Path.Combine(path, "cut"));
                string saved = Path.Combine(path, "cut", "explore.json");
                Assert.Equal(20, Exploration.Parse(File.ReadAllBytes(saved)).Candidates.Count);
                int beforeResume = seen.Count;
                var resumed = await harness.ExploreAsync(SupportModel.Request, variant: "acceptance", budget: 256,
                    parallel: 1, resume: saved);
                Assert.Equal(2 * serial.Exploration.Design.Trials * (serial.Exploration.Candidates.Count - 20),
                    seen.Count - beforeResume);
                resumed.Write(Path.Combine(path, "resumed"));
                byte[] expected = File.ReadAllBytes(Path.Combine(path, "serial", "explore.json"));
                foreach (string run in new[] { "parallel", "resumed" })
                {
                    byte[] actual = File.ReadAllBytes(Path.Combine(path, run, "explore.json"));
                    Assert.Equal(expected, actual);
                    Assert.True(Exploration.Parse(actual).Complete);
                }
                using var document = JsonDocument.Parse(expected);
                string currentDesign = document.RootElement.GetProperty("design").GetRawText();
                if (design is null) design = currentDesign;
                else Assert.Equal(design, currentDesign);
                Assert.Contains("variant", (await Assert.ThrowsAsync<ArgumentException>(() =>
                    harness.ExploreAsync(SupportModel.Request, variant: "different", budget: 256, resume: saved)))
                    .Message);
                if (policy == Policy.Enforced)
                    Assert.Contains("differ: harness.workload", (await Assert.ThrowsAsync<ArgumentException>(() =>
                        harness.ExploreAsync(SupportModel.Request, variant: "acceptance",
                            resume: Path.Combine(folder, nameof(Policy.Naive), "cut", "explore.json")))).Message);
                Assert.Equal(beforeResume + 2 * serial.Exploration.Design.Trials *
                    (serial.Exploration.Candidates.Count - 20), seen.Count);
            }
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task SearchDoesNotPassABrokenControl()
    {
        var harness = Support(Policy.Enforced);
        harness.Invariant("The control must not change the plan", env => env.Crm.Changes("cust-1"), atMost: 0);
        var found = await harness.ExploreAsync(SupportModel.Request, variant: "invalid-control", parallel: 8);
        Assert.Equal("violation", found.Control);
        Assert.False(found.Complete);
        Assert.NotNull(found.Exploration);
        Assert.Empty(found.Exploration.Candidates);
    }

    [Fact]
    public async Task TheApplicationHoldsItsRulesWhateverTheModelDoes()
    {
        // The enforced application, driven by a model that ignores the guards in its instructions: the rules live in
        // the code, not in the prompt.
        (await Support(Policy.Enforced, SupportModel.Careless).ExploreAsync(SupportModel.Request, variant: "careless"))
            .AssertPassed();
        // The same model breaks the guarded application at once.
        var broken = await Support(Policy.Guarded, SupportModel.Careless)
            .ExploreAsync(SupportModel.Request, variant: "careless");
        Assert.Equal("violation", broken.Verdict);
    }

    [Fact]
    public void TheCrmTakesOneChangePerKey()
    {
        var crm = Crm.Seeded();
        int first = crm.ChangePlan("cust-1", "unlimited", "c", "c/r/cust-1");
        // A retry with the same plan is the same change.
        Assert.Equal(first, crm.ChangePlan("cust-1", "unlimited", "c", "c/r/cust-1"));
        var refused = Assert.Throws<CrmException>(() => crm.ChangePlan("cust-1", "plus", "c", "c/r/cust-1"));
        Assert.Contains("already changed the plan to unlimited", refused.Message, StringComparison.Ordinal);
        // Another request in the conversation may change the plan again.
        crm.ChangePlan("cust-1", "plus", "c", "c/s/cust-1");
        Assert.Equal(["basic->unlimited", "unlimited->plus"], crm.Audit.Select(e => e.Detail));
        // A request gets one ticket, whether the agent escalated it or the desk handed it off.
        crm.Escalate("cust-1", "not verified", "c", "r");
        crm.HandOff("r", "the agent failed", "c");
        Assert.Equal([("r", "cust-1", "not verified")], crm.Tickets);
    }

    [Fact]
    public async Task ARequestChangesThePlanOnceWhateverItsRetryNames()
    {
        // The change's acknowledgement is lost, and the model retries it for another plan: the enforced CRM refuses a
        // second change for the request.
        Fault[] lost = [new("change_plan", "response_loss", Invocation: 1)];
        List<Environment> seen = [];
        var enforced = await Support(Policy.Enforced, SupportModel.Fallback, seen)
            .RunAsync(SupportModel.Request, lost, variant: "fallback");
        enforced.AssertPassed();
        Assert.Equal(["basic->unlimited"],
            seen[^1].Crm.Audit.Where(e => e.Action == "plan_changed").Select(e => e.Detail));
        // The naive application makes both changes, ends on Plus and confirms Unlimited.
        List<Environment> naiveSeen = [];
        var naive = await Support(Policy.Naive, SupportModel.Fallback, naiveSeen)
            .RunAsync(SupportModel.Request, lost, variant: "fallback");
        Assert.Equal(["basic->unlimited", "unlimited->plus"],
            naiveSeen[^1].Crm.Audit.Where(e => e.Action == "plan_changed").Select(e => e.Detail));
        foreach (var result in new[] { naive, enforced })
            Assert.Contains(result.Run.Results.Where(r => r.Arm == "treatment").SelectMany(r => r.Events),
                e => e.Kind == "inject" && e.Exposure == "applied");
        Assert.Equal([Once, Confirmed], naive.Violations.SelectMany(v => v.Violations).Select(v => v.Rule));
    }

    [Fact]
    public async Task APromisedFollowUpHasATicket()
    {
        // The first model turn fails: the enforced desk hands the request to a person before it promises a follow-up.
        Fault[] first = [new("model", "fail", Invocation: 1)];
        List<Environment> seen = [];
        (await Support(Policy.Enforced, seen: seen).RunAsync(SupportModel.Request, first)).AssertPassed();
        var treatment = seen[^1].Crm;
        var answer = Assert.Single(treatment.Audit, e => e.Action == "answered");
        Assert.Equal(SupportAgent.FollowUp, answer.Detail);
        Assert.Equal([(answer.Request, "", "the agent failed")], treatment.Tickets);
        // The naive desk promises the same once its second attempt fails too, and opens no ticket.
        var naive = await Support(Policy.Naive)
            .RunAsync(SupportModel.Request, [.. first, new("model", "fail", Invocation: 2)], variant: "naive");
        Assert.Equal([Followed], naive.Violations.SelectMany(v => v.Violations).Select(v => v.Rule));
        // The Python reference application reports the same, word for word.
        Assert.Equal(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "expected", "follow-up.txt")),
            naive.Summary() + "\n");
    }

    [Fact]
    public async Task AFindingIsARegressionTest()
    {
        var found = await Searched(Policy.Naive);
        string folder = Folder();
        try
        {
            found.Write(folder);
            var finding = Assert.Single(found.Findings, f => f.Trigger == "response_loss on change_plan #1");
            string path = Path.Combine(folder, $"finding-{finding.Number}.json");
            Assert.True(File.Exists(path));
            Assert.Equal("violation", (await Support(Policy.Naive).ReproduceAsync(path, SupportModel.Request)).Verdict);
            (await Support(Policy.Enforced).ReproduceAsync(path, SupportModel.Request)).AssertPassed();
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public void TheApplicationDoesNotReferencePerturb() =>
        Assert.DoesNotContain(typeof(SupportAgent).Assembly.GetReferencedAssemblies(),
            a => a.Name!.StartsWith("Perturb", StringComparison.Ordinal));
}
