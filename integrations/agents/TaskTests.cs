using System.Text.Json;
using A2A;
using A2A.AspNetCore;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Perturb;
using Perturb.Adapters;

// Through A2AWireHandler, the A2A .NET SDK's client reads a task that a fault failed as it reads a task that the agent
// itself failed, while the agent knows the task as it is: completed, or not at all.
static class TaskTests
{
    private static readonly Uri Refunds = new("http://localhost/agents/refunds");

    private static void Require(bool condition, string name)
    {
        if (!condition) throw new InvalidOperationException($"Task test failed: {name}");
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

    private static async Task<string> SendAsync(A2AClient client, string text, CancellationToken cancellationToken)
    {
        var response = await client.SendMessageAsync(new SendMessageRequest
        {
            Message = new Message { MessageId = "m-1", Role = Role.User, Parts = [Part.FromText(text)] },
        }, cancellationToken);
        return response.Task!.Id;
    }

    // What the client read of a task: the error of GetTask, or the state and history that GetTask reads and the errors
    // of CancelTask and SubscribeToTask, each a code and a message with the task id as <task>.
    private sealed record Seen(string? Missing, TaskState? State = null, int History = 0, int Brief = 0,
        (A2AErrorCode Code, string Message)? Cancel = null, (A2AErrorCode Code, string Message)? Subscribe = null)
    {
        public bool Agrees(Seen other) => (State, Cancel?.Code, Subscribe?.Code) ==
            (other.State, other.Cancel?.Code, other.Subscribe?.Code) && Missing == other.Missing;
    }

    private static async Task<Seen> ObserveAsync(A2AClient client, string task, CancellationToken cancellationToken)
    {
        async Task<(A2AErrorCode, string)?> Error(Func<Task> call)
        {
            try
            {
                await call();
            }
            catch (A2AException error)
            {
                return (error.ErrorCode, error.Message.Replace(task, "<task>", StringComparison.Ordinal));
            }
            return null;
        }

        if (await Error(() => client.GetTaskAsync(new GetTaskRequest { Id = task }, cancellationToken)) is { } missing)
            return new Seen($"{missing.Item1}");
        var whole = await client.GetTaskAsync(new GetTaskRequest { Id = task }, cancellationToken);
        var brief = await client.GetTaskAsync(new GetTaskRequest { Id = task, HistoryLength = 0 }, cancellationToken);
        var cancel = await Error(() => client.CancelTaskAsync(new CancelTaskRequest { Id = task }, cancellationToken));
        var subscribe = await Error(async () =>
        {
            await foreach (var _ in client.SubscribeToTaskAsync(new SubscribeToTaskRequest { Id = task },
                cancellationToken))
            {
            }
        });
        return new Seen(null, whole.Status.State, whole.History?.Count ?? 0, brief.History?.Count ?? 0, cancel,
            subscribe);
    }

    private static async Task<(Run Run, List<(Seen Client, Seen Agent, Seen Failed, int Refunds)> Seen)> ExerciseAsync(string kind)
    {
        var ledger = new List<string>();
        var seen = new List<(Seen Client, Seen Agent, Seen Failed, int Refunds)>();
        var issue = AIFunctionFactory.Create((string order_id, int amount_cents) =>
        {
            ledger.Add(order_id);
            return "refunded";
        }, "issue_refund", "Issues a refund.");
        var operations = new Dictionary<string, OperationKind> { ["issue_refund"] = OperationKind.Write };
        var registry = new ScenarioRegistry();
        registry.Register("tasks", operations, _ => new Lambda(async (trial, cancellationToken) =>
        {
            ledger.Clear();
            var builder = WebApplication.CreateSlimBuilder();
            builder.Logging.ClearProviders();
            builder.WebHost.UseTestServer();
            await using var app = builder.Build();
            await using var server = new A2AServer(new RefundScenario.Delegate(issue), new InMemoryTaskStore(),
                new ChannelEventNotifier(), NullLogger<A2AServer>.Instance, new A2AServerOptions());
            app.MapA2A(server, Refunds.AbsolutePath);
            await app.StartAsync(cancellationToken);
            try
            {
                using var through = new HttpClient(new A2AWireHandler(trial, app.GetTestServer().CreateHandler(),
                    new Dictionary<string, string> { [Refunds.ToString()] = "issue_refund" },
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => ValueTask.FromResult<object?>(ledger.Count),
                    }));
                using var direct = new HttpClient(app.GetTestServer().CreateHandler());
                var client = new A2AClient(Refunds, through);
                var agent = new A2AClient(Refunds, direct);
                var refund = JsonSerializer.Serialize(new { order_id = "order-1", amount_cents = 3500 });
                var task = await SendAsync(client, refund, cancellationToken);
                // A task that the agent itself fails: its text is not the tool's arguments.
                var rejected = await SendAsync(agent, "refund order-1", cancellationToken);
                seen.Add((await ObserveAsync(client, task, cancellationToken),
                    await ObserveAsync(agent, task, cancellationToken),
                    await ObserveAsync(agent, rejected, cancellationToken), ledger.Count));
            }
            finally
            {
                await app.StopAsync(CancellationToken.None);
            }
        }));
        var plan = Experiment.Create("tasks", "tasks", "A failed task stays failed.",
            [new Fault("issue_refund", kind)], [new Check("min", "done", 1)],
            customFaults: A2AWireHandler.Faults.Keys.ToHashSet(), apiVersion: Experiment.V3);
        var run = await new Runner(registry, A2AWireHandler.Faults).RunAsync(plan);
        return (run, seen);
    }

    public static async Task<int> RunAsync()
    {
        foreach (var kind in new[] { "task_failed", "task_failed_after_commit" })
        {
            var (run, seen) = await ExerciseAsync(kind);
            var after = kind == "task_failed_after_commit";
            Require(run.Results.Count == 2 && seen.Count == 2, kind + " arms");
            var (control, treatment) = (seen[0], seen[1]);
            Require(run.Results.All(r => r.Outcome == "Passed"), kind + " outcomes");
            Require(run.Results[1].Events.Select(e => e.Kind)
                .SequenceEqual(after ? ["call", "inject", "commit"] : ["call", "inject"]), kind + " events");
            // Without a fault, the client and the agent agree that the task completed.
            Require(control.Client == control.Agent && control.Client.State == TaskState.Completed, kind + " control");
            // The client reads the fault's task as the agent's own failure, by state and error codes; the messages
            // and the history are the A2A Python SDK's server's.
            Require(treatment.Failed.State == TaskState.Failed && treatment.Client.Agrees(treatment.Failed),
                kind + " agreement");
            Require(treatment.Client == new Seen(null, TaskState.Failed, 1, 0,
                (A2AErrorCode.TaskNotCancelable, "Task cannot be canceled"),
                (A2AErrorCode.UnsupportedOperation, "Task <task> is in terminal state: TASK_STATE_FAILED")),
                kind + " answers");
            // The agent knows otherwise: the write ran and completed, or never arrived.
            Require(after
                ? treatment.Agent.State == TaskState.Completed && treatment.Refunds == 1
                : treatment.Agent == new Seen($"{A2AErrorCode.TaskNotFound}") && treatment.Refunds == 0,
                kind + " agent");
            Console.WriteLine($"{kind} dotnet: the client reads {treatment.Client.State}, " +
                $"{treatment.Client.Cancel?.Code}, {treatment.Client.Subscribe?.Code}; the agent's own failure " +
                $"{treatment.Failed.State}, {treatment.Failed.Cancel?.Code}, {treatment.Failed.Subscribe?.Code}; " +
                $"the agent {treatment.Agent.Missing ?? treatment.Agent.State.ToString()}");
        }
        return 0;
    }
}
