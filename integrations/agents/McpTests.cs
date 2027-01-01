using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol;
using Perturb;
using Perturb.Adapters;

// Through McpWireHandler, the MCP .NET SDK's client and its ASP.NET Core server meet rpc_error: the refund runs once,
// the client throws the injected JSON-RPC error in place of its result, and the session goes on.
static class McpTests
{
    private const string Injected = "Perturb injected rpc_error: the server failed after the tool ran";

    private static void Require(bool condition, string name)
    {
        if (!condition) throw new InvalidOperationException($"MCP test failed: {name}");
    }

    private delegate Task Body(Trial trial, CancellationToken cancellationToken);

    private sealed class Lambda(Body body) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await body(trial, cancellationToken);
            return new Dictionary<string, int> { ["done"] = 1 };
        }

        public ValueTask DisposeAsync() => default;
    }

    // The media type of each tools/call answer that reaches the handler.
    private sealed class Media(HttpMessageHandler inner, List<string> types) : DelegatingHandler(inner)
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            var calls = request.Content is { } content &&
                (await content.ReadAsStringAsync(cancellationToken)).Contains("\"tools/call\"", StringComparison.Ordinal);
            var response = await base.SendAsync(request, cancellationToken);
            if (calls) types.Add(response.Content.Headers.ContentType?.MediaType ?? "none");
            return response;
        }
    }

    public static async Task<int> RunAsync()
    {
        // The control runs first, then the treatment.
        var seen = new List<(List<string> Results, int Refunds)>();
        var types = new List<string>();
        var registry = new ScenarioRegistry();
        registry.Register("adapters", new Dictionary<string, OperationKind>
        {
            ["issue_refund"] = OperationKind.Write,
            ["refund_status"] = OperationKind.Read,
        }, _ => new Lambda(async (trial, ct) =>
        {
            var ledger = new Ledger();
            var results = new List<string>();
            await RefundScenario.ServeHttpAsync(RefundScenario.Tools(trial, ledger, "broken"), true,
                inner => new McpWireHandler(trial, new Media(inner, types),
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => new(ledger.Entries.Count),
                    }),
                async (mcp, token) =>
                {
                    // The server writes a tool's string result as JSON text.
                    foreach (var (name, arguments) in new (string, Dictionary<string, object?>)[]
                    {
                        ("issue_refund", new() { ["order_id"] = "order-1", ["amount_cents"] = 3500 }),
                        ("refund_status", new() { ["order_id"] = "order-1" }),
                    })
                    {
                        try
                        {
                            var result = await mcp.CallToolAsync(name, arguments, cancellationToken: token);
                            results.Add(((ModelContextProtocol.Protocol.TextContentBlock)result.Content[0]).Text);
                        }
                        catch (McpException error)
                        {
                            results.Add($"{error.GetType().Name}: {error.Message}");
                        }
                    }
                    return true;
                }, ct);
            seen.Add((results, ledger.Count("order-1")));
        }));
        var plan = Experiment.Create("adapters", "adapters", "Adapters surface faults natively.",
            [new Fault("issue_refund", "rpc_error")], [new Check("min", "done", 1)],
            customFaults: McpWireHandler.Faults.Keys.ToHashSet(), apiVersion: Experiment.V3,
            sampling: "scripted");
        var run = await new Runner(registry, McpWireHandler.Faults).RunAsync(plan);
        var treated = run.Results[1];
        Require((treated.Outcome, treated.Error) == ("Passed", null), $"the treatment passes: {treated.Error}");
        Require(treated.Events.Where(e => e.Kind != "mark").Select(e => (e.Kind, e.Name, e.Exposure)).SequenceEqual(
            [("call", "issue_refund", null), ("inject", "rpc_error", "applied"), ("commit", "issue_refund", null),
                ("call", "refund_status", null)]), "the events");
        Require(seen[0].Results.SequenceEqual(["\"rf-1\"", "\"refunded\""]) && seen[0].Refunds == 1,
            $"the control: {string.Join(", ", seen[0].Results)}, {seen[0].Refunds}");
        var erred = seen[1].Results[0];
        Require(erred.StartsWith("McpProtocolException: ", StringComparison.Ordinal) &&
            erred.EndsWith(Injected, StringComparison.Ordinal), $"the client throws the injected error: {erred}");
        Require(seen[1].Results[1] == "\"refunded\"" && seen[1].Refunds == 1, "the session goes on");
        Require(types.Count > 0 && types.All(t => t == "text/event-stream"), $"the server streams: {string.Join(", ", types)}");
        Console.WriteLine($"rpc_error dotnet: the client reads {erred}; the server answers {types[0]}");
        return 0;
    }
}
