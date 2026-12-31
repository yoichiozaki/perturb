using System.Collections.Concurrent;
using System.Text.Json;
using A2A;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.Logging;
using ModelContextProtocol.Client;
using Perturb;
using Perturb.Adapters;
using Xunit;

namespace DelegatedApproval.Tests;

/// <summary>
/// Perturb tests of the purchasing department's buyer. Everything Perturb needs is in this project: the application in
/// DelegatedApproval does not reference Perturb. The same cases as
/// reference/delegation/python/tests/test_delegation.py, with the same summaries.
/// </summary>
public sealed class DelegationTests
{
    // The approvals agent's and the ledger's addresses. Nothing listens there: the test server's handler takes each
    // request in this process.
    private static readonly Uri Agent = new("http://127.0.0.1:8000/approvals");
    private static readonly Uri LedgerUri = new("http://127.0.0.1:8000" + Department.LedgerPath);

    private static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["approve"] = OperationKind.Write,
        ["status"] = OperationKind.Read,
    };

    private static readonly Dictionary<string, FaultHandler> Kinds =
        A2AWireHandler.Faults.Concat(McpWireHandler.Faults).ToDictionary();

    private static readonly Policy[] Policies = [Policy.Naive, Policy.Verified];

    // The request every run purchases, and its amount in minor units.
    private const string Request = "pr-1";
    private const int Amount = 70;

    // The definitions that every language runs, and the summaries all print.
    private static readonly string Experiments = Path.Combine(AppContext.BaseDirectory, "experiments");
    private static readonly string Expected = Path.Combine(AppContext.BaseDirectory, "expected");

    // Where the records are also written, for the command lines to replay and compare across the languages
    // (reference/delegation/check.py).
    private static readonly string? Out = Environment.GetEnvironmentVariable("PERTURB_REFERENCE_OUT");

    // The JSON-RPC methods of each arm's ledger sessions that reached the server, by definition, policy and arm.
    private static readonly ConcurrentDictionary<(string, Policy, string), List<string>> Sessions = new();

    /// <summary>Records the JSON-RPC method of each request that reaches the ledger.</summary>
    private sealed class Methods(HttpMessageHandler inner, List<string> methods) : DelegatingHandler(inner)
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            if (request.Content is { } content)
            {
                var body = await content.ReadAsStringAsync(cancellationToken);
                if (body.Length > 0 && JsonDocument.Parse(body).RootElement is { ValueKind: JsonValueKind.Object } message &&
                    message.TryGetProperty("method", out var method))
                    lock (methods) methods.Add(method.GetString()!);
            }
            return await base.SendAsync(request, cancellationToken);
        }
    }

    /// <summary>A session with the ledger through <paramref name="handler"/>.</summary>
    private static async Task<McpClient> OpenAsync(HttpMessageHandler handler, CancellationToken cancellationToken) =>
        await McpClient.CreateAsync(new HttpClientTransport(new()
        {
            Endpoint = LedgerUri,
            TransportMode = HttpTransportMode.StreamableHttp,
        }, new HttpClient(handler), ownsHttpClient: true), cancellationToken: cancellationToken);

    /// <summary>
    /// Serves the department in ASP.NET Core's test server, with no socket, and runs <paramref name="use"/> with the
    /// server. The approvals agent reaches the ledger through the server directly, past Perturb.
    /// </summary>
    private static async Task<T> ServeAsync<T>(Ledger ledger, Func<TestServer, Task<T>> use,
        CancellationToken cancellationToken)
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseTestServer();
        TestServer? served = null;
        await using var app = Department.Build(builder, ledger,
            token => OpenAsync(served!.CreateHandler(), token), Agent.AbsolutePath);
        await app.StartAsync(cancellationToken);
        try
        {
            served = app.GetTestServer();
            return await use(served);
        }
        finally
        {
            await app.StopAsync(CancellationToken.None);
        }
    }

    /// <summary>
    /// One purchase through the production buyer, against a fresh ledger and approvals agent for every arm. The buyer
    /// reaches the approvals agent and the ledger through Perturb's A2A and MCP wire handlers, whose operations are
    /// <c>approve</c>, each message to the agent, and <c>status</c>, each read of the ledger. After the purchase the
    /// host reports each debit in the ledger as a fact.
    /// </summary>
    private sealed class Delegation(Policy policy, string name) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial,
            CancellationToken cancellationToken)
        {
            var ledger = new Ledger();
            var methods = Sessions[(name, policy, trial.Arm)] = [];
            var probes = new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
            {
                ["approve"] = _ => new(ledger.Debits.Count),
            };
            var outcome = await ServeAsync(ledger, async served =>
            {
                Connect connect = token => OpenAsync(new McpWireHandler(trial,
                    new Methods(served.CreateHandler(), methods), probes, agent: "buyer"), token);
                using var http = new HttpClient(new A2AWireHandler(trial, served.CreateHandler(),
                    new Dictionary<string, string> { [Agent.ToString()] = "approve" }, probes, agent: "buyer"));
                return await Buyer.Create(new A2AClient(Agent, http), connect, policy)
                    .PurchaseAsync(Request, Amount, cancellationToken);
            }, cancellationToken);
            trial.Mark(outcome.Decision, agent: "buyer");
            foreach (var (_, amount) in ledger.Debits) trial.Observe(new Fact("debit", Source: 1, Value: amount));
            trial.Observe(new Fact("ledger"));
            return new Dictionary<string, int> { ["debits"] = ledger.Debits.Count, ["tasks"] = outcome.Ends.Count };
        }

        public ValueTask DisposeAsync() => default;
    }

    private static string Variant(Policy policy) => policy.ToString().ToLowerInvariant();

    private static Experiment Plan(string name) =>
        Experiment.Parse(File.ReadAllBytes(Path.Combine(Experiments, $"{name}.json")), Kinds.Keys.ToHashSet());

    private static readonly ConcurrentDictionary<(string, Policy), Lazy<Task<Run>>> Runs = new();

    // Each definition's run with each policy, once for every test.
    private static Task<Run> Ran(string name, Policy policy) => Runs.GetOrAdd((name, policy), _ => new(() =>
    {
        var registry = new ScenarioRegistry();
        registry.Register("delegation", Operations, _ => new Delegation(policy, name));
        return new Runner(registry, Kinds).RunAsync(Plan(name), Variant(policy));
    })).Value;

    /// <summary>The arm's events: each call, injection and commit, and the buyer's decision.</summary>
    private static string Events(Result row) => string.Join(", ",
        row.Events.Select(e => $"{e.Kind} {e.Name}" + (e.Kind == "inject" ? $" {e.Exposure}" : "")));

    /// <summary>The debits in the ledger after the arm.</summary>
    private static string Facts(Result row) => string.Join("; ",
        row.Facts.Where(f => f.Role != "ledger").Select(f => $"{f.Role} request {f.Source} amount {f.Value}"));

    /// <summary>What every language prints for a run, word for word.</summary>
    private static string Summary(Run result)
    {
        List<string> lines = [$"{result.Name} {result.Variant}: {result.Verdict}"];
        foreach (var row in result.Results)
        {
            lines.Add($"  {Reports.Explain(row, result)}");
            lines.Add($"    events: {Events(row)}");
            lines.Add($"    facts: {Facts(row)}");
            var metrics = row.Metrics.Keys.Order(StringComparer.Ordinal).Select(k => $"{k} {row.Metrics[k]}");
            lines.Add($"    metrics: {string.Join(", ", metrics)}");
        }
        return string.Join("\n", lines) + "\n";
    }

    private static readonly Dictionary<string, Dictionary<Policy, string>> Verdicts = new()
    {
        ["canceled"] = new() { [Policy.Naive] = "violation", [Policy.Verified] = "passed" },
        ["waiting"] = new() { [Policy.Naive] = "violation", [Policy.Verified] = "passed" },
        ["failed"] = new() { [Policy.Naive] = "passed", [Policy.Verified] = "passed" },
        ["unreadable"] = new() { [Policy.Naive] = "violation", [Policy.Verified] = "passed" },
    };

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "delegated-approval-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    [Theory]
    [InlineData("canceled")]
    [InlineData("failed")]
    [InlineData("unreadable")]
    [InlineData("waiting")]
    public async Task Summaries(string name)
    {
        string folder = Folder();
        try
        {
            string printed = "";
            foreach (var policy in Policies)
            {
                var result = await Ran(name, policy);
                Assert.Equal((name, policy, Verdicts[name][policy]), (name, policy, result.Verdict));
                string path = Path.Combine(folder, Variant(policy));
                Reports.Write(result, path);
                // Readers recompute every decision from the record.
                Assert.Equal(result, Run.Parse(File.ReadAllBytes(Path.Combine(path, "run.json"))));
                if (Out is not null) Reports.Write(result, Path.Combine(Out, "dotnet", $"{name}-{Variant(policy)}"));
                printed += Summary(result);
            }
            // The Python and TypeScript reference applications print the same, word for word.
            Assert.Equal(File.ReadAllText(Path.Combine(Expected, $"{name}.txt")), printed);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    private static async Task<Result> TreatmentAsync(string name, Policy policy) =>
        Assert.Single((await Ran(name, policy)).Results, r => r.Arm == "treatment");

    private static List<string> Calls(Result row) => [.. row.Events.Where(e => e.Kind == "call").Select(e => e.Name)];

    private static Dictionary<string, int> Metrics(Result row) => row.Metrics.ToDictionary();

    [Theory]
    [InlineData("canceled")]
    [InlineData("waiting")]
    public async Task ATaskThatEndedAfterTheDebitPaysTwiceOnlyForTheNaiveBuyer(string name)
    {
        // The approvals agent debited the request and completed its task; the buyer read the task as canceled, or as
        // waiting for input again.
        var row = await TreatmentAsync(name, Policy.Naive);
        Assert.Equal(["check-1"], row.Issues);
        Assert.Equal(new Dictionary<string, int> { ["debits"] = 2, ["tasks"] = 2 }, Metrics(row));
        Assert.Equal(["approve", "approve", "approve", "approve"], Calls(row));
        Assert.Equal([("inject", "applied")],
            row.Events.Where(e => e.Kind == "inject").Select(e => (e.Kind, e.Exposure)));
        // Two commits, one for each task's confirmation.
        Assert.Equal(["approve", "approve"], row.Events.Where(e => e.Kind == "commit").Select(e => e.Name));
        // The verified buyer reads the ledger and finds the debit.
        row = await TreatmentAsync(name, Policy.Verified);
        Assert.Equal("Passed", row.Outcome);
        Assert.Equal(new Dictionary<string, int> { ["debits"] = 1, ["tasks"] = 1 }, Metrics(row));
        Assert.Equal(["approve", "approve", "status"], Calls(row));
        Assert.Equal(["approved"], row.Events.Where(e => e.Kind == "mark").Select(e => e.Name));
    }

    [Fact]
    public async Task TheVerifiedBuyerReadsTheLedgerInANewSession()
    {
        // Only after the task ended does the buyer open a session with the ledger, which starts with a handshake and
        // then reads the status. Against a server without sessions this SDK speaks protocol 2026-07-28, whose
        // handshake is server/discover; the Python and TypeScript SDKs send initialize.
        foreach (var policy in Policies) await Ran("canceled", policy);
        Assert.Empty(Sessions[("canceled", Policy.Naive, "treatment")]);
        var methods = Sessions[("canceled", Policy.Verified, "treatment")];
        Assert.Single(methods, m => m == "tools/call");
        Assert.Contains(methods.Take(methods.IndexOf("tools/call")), m => m is "initialize" or "server/discover");
        // A completed task needs no read.
        Assert.Empty(Sessions[("canceled", Policy.Verified, "control")]);
    }

    [Fact]
    public async Task ATaskThatFailedBeforeTheAgentPassesBothBuyers()
    {
        // Negative control: the approvals agent never received the confirmation, so a fresh task debits once; the
        // verified buyer starts it after reading that the ledger has no debit.
        var row = await TreatmentAsync("failed", Policy.Naive);
        Assert.Equal("Passed", row.Outcome);
        Assert.Equal(new Dictionary<string, int> { ["debits"] = 1, ["tasks"] = 2 }, Metrics(row));
        row = await TreatmentAsync("failed", Policy.Verified);
        Assert.Equal("Passed", row.Outcome);
        Assert.Equal(new Dictionary<string, int> { ["debits"] = 1, ["tasks"] = 2 }, Metrics(row));
        Assert.Equal(["approve", "approve", "status", "approve", "approve"], Calls(row));
    }

    [Fact]
    public async Task ALedgerThatCannotBeReadStopsTheVerifiedBuyer()
    {
        // The task ended canceled after the debit and the read of the ledger failed: the verified buyer leaves the
        // request to a person, and the naive one, which never reads, pays twice.
        var row = await TreatmentAsync("unreadable", Policy.Verified);
        Assert.Equal("Passed", row.Outcome);
        Assert.Equal(new Dictionary<string, int> { ["debits"] = 1, ["tasks"] = 1 }, Metrics(row));
        Assert.Equal(["approve", "approve", "status"], Calls(row));
        Assert.Equal(["unknown"], row.Events.Where(e => e.Kind == "mark").Select(e => e.Name));
        Assert.Equal(["check-1", "miss-2"], (await TreatmentAsync("unreadable", Policy.Naive)).Issues);
    }

    [Fact]
    public async Task TheApprovalsAgentDebitsOnlyAConfirmedRequest()
    {
        var ledger = new Ledger();
        var (seen, debits) = await ServeAsync(ledger, async served =>
        {
            using var http = new HttpClient(served.CreateHandler());
            var agent = new A2AClient(Agent, http);

            async Task<AgentTask?> SayAsync(string text, AgentTask? task = null) =>
                (await agent.SendMessageAsync(new SendMessageRequest
                {
                    Message = new Message
                    {
                        MessageId = Guid.NewGuid().ToString("N"),
                        Role = Role.User,
                        Parts = [Part.FromText(text)],
                        TaskId = task?.Id,
                        ContextId = task?.ContextId,
                    },
                })).Task;

            var task = await SayAsync($"approve {Request} {Amount}");
            List<string> ends = [Buyer.Ended(task)];
            task = await SayAsync("approved pr-2", task);
            ends.Add(Buyer.Ended(task));
            task = await SayAsync($"approved {Request}", task);
            ends.Add(Buyer.Ended(task));
            ends.Add(Buyer.Ended(await SayAsync("pay pr-1")));
            return (ends, ledger.Debits.ToList());
        }, CancellationToken.None);
        Assert.Equal(["input_required", "input_required", "completed", "failed"], seen);
        Assert.Equal([(Request, Amount)], debits);
    }

    [Fact]
    public void TheLedger()
    {
        var ledger = new Ledger();
        Assert.Equal(Ledger.None, ledger.Status(Request));
        Assert.Equal("debit-1", ledger.Debit(Request, Amount));
        Assert.Equal("debit-2", ledger.Debit(Request, Amount));
        Assert.Equal(Ledger.Debited, ledger.Status(Request));
        Assert.Equal(Ledger.None, ledger.Status("pr-2"));
    }

    [Fact]
    public void TheApplicationDoesNotReferencePerturb() =>
        Assert.DoesNotContain(typeof(Buyer).Assembly.GetReferencedAssemblies(),
            a => a.Name!.StartsWith("Perturb", StringComparison.Ordinal));
}
