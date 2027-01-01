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

// Through A2AWireHandler, the A2A .NET SDK's client reads a task that a fault failed, canceled or left waiting for
// input as it reads such a task of the agent itself, while the agent knows the task as it is: completed, or not at all.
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

    // Serves handler as the refunds agent and runs use with a client through an A2AWireHandler and one direct to it.
    private static async Task ServeAsync(Trial trial, IAgentHandler handler, List<string> ledger,
        Func<A2AClient, A2AClient, Task> use, CancellationToken cancellationToken)
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseTestServer();
        await using var app = builder.Build();
        await using var server = new A2AServer(handler, new InMemoryTaskStore(), new ChannelEventNotifier(),
            NullLogger<A2AServer>.Instance, new A2AServerOptions());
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
            await use(new A2AClient(Refunds, through), new A2AClient(Refunds, direct));
        }
        finally
        {
            await app.StopAsync(CancellationToken.None);
        }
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
            await ServeAsync(trial, new RefundScenario.Delegate(issue), ledger, async (client, agent) =>
            {
                var refund = JsonSerializer.Serialize(new { order_id = "order-1", amount_cents = 3500 });
                var task = await SendAsync(client, refund, cancellationToken);
                // A task that the agent itself fails: its text is not the tool's arguments.
                var rejected = await SendAsync(agent, "refund order-1", cancellationToken);
                seen.Add((await ObserveAsync(client, task, cancellationToken),
                    await ObserveAsync(agent, task, cancellationToken),
                    await ObserveAsync(agent, rejected, cancellationToken), ledger.Count));
            }, cancellationToken);
        }));
        var plan = Experiment.Create("tasks", "tasks", "A failed task stays failed.",
            [new Fault("issue_refund", kind)], [new Check("min", "done", 1)],
            customFaults: A2AWireHandler.Faults.Keys.ToHashSet(), apiVersion: Experiment.V3,
            sampling: "scripted");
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
        await EndedTasksAsync();
        return 0;
    }

    // An agent that cancels a task whose text is "cancel" with a message, asks for input on one whose text is "ask"
    // and cancels a waiting task without a message; it hands every other task to the refund agent.
    private sealed class Ends(AIFunction tool) : IAgentHandler
    {
        private readonly RefundScenario.Delegate inner = new(tool);

        public async Task ExecuteAsync(RequestContext context, AgentEventQueue eventQueue,
            CancellationToken cancellationToken)
        {
            if (context.UserText is not ("cancel" or "ask"))
            {
                await inner.ExecuteAsync(context, eventQueue, cancellationToken);
                return;
            }
            var updater = new TaskUpdater(eventQueue, context.TaskId, context.ContextId);
            await updater.SubmitAsync(cancellationToken: cancellationToken);
            var said = new Message
            {
                Role = Role.Agent,
                MessageId = Guid.NewGuid().ToString("N"),
                ContextId = context.ContextId,
                TaskId = context.TaskId,
                Parts = [Part.FromText("which order?")],
            };
            if (context.UserText == "ask")
            {
                await updater.RequireInputAsync(said, cancellationToken: cancellationToken);
                return;
            }
            // TaskUpdater cancels without a message.
            await eventQueue.EnqueueStatusUpdateAsync(new TaskStatusUpdateEvent
            {
                TaskId = context.TaskId,
                ContextId = context.ContextId,
                Status = new A2A.TaskStatus { State = TaskState.Canceled, Message = said, Timestamp = DateTimeOffset.UtcNow },
            }, cancellationToken);
        }

        public async Task CancelAsync(RequestContext context, AgentEventQueue eventQueue,
            CancellationToken cancellationToken) =>
            await new TaskUpdater(eventQueue, context.TaskId, context.ContextId)
                .CancelAsync(cancellationToken: cancellationToken);
    }

    // The state, the history with and without historyLength 0, and whether the status has a message, as GetTask reads
    // them.
    private sealed record Look(TaskState State, int History, int Brief, bool Said);

    // What a client reads about a task that has ended: GetTask, and the errors of CancelTask and SubscribeToTask.
    private sealed record Ended(Look Look, (A2AErrorCode Code, string Message)? Cancel,
        (A2AErrorCode Code, string Message)? Subscribe);

    // What a client reads about a waiting task: GetTask, the states that a subscription streams, the task that
    // CancelTask answers, and then what it reads about the canceled task.
    private sealed record Waited(Look First, string? Events, (TaskState State, int History, bool Said) Canceled,
        Ended After);

    private static async Task<(A2AErrorCode, string)?> ErrorAsync(Func<Task> call, string task)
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

    private static async Task<Look> LookAsync(A2AClient client, string task, CancellationToken cancellationToken)
    {
        var whole = await client.GetTaskAsync(new GetTaskRequest { Id = task }, cancellationToken);
        var brief = await client.GetTaskAsync(new GetTaskRequest { Id = task, HistoryLength = 0 }, cancellationToken);
        return new Look(whole.Status.State, whole.History?.Count ?? 0, brief.History?.Count ?? 0,
            whole.Status.Message is not null);
    }

    private static async Task<Ended> EndedAsync(A2AClient client, string task, CancellationToken cancellationToken) =>
        new(await LookAsync(client, task, cancellationToken),
            await ErrorAsync(() => client.CancelTaskAsync(new CancelTaskRequest { Id = task }, cancellationToken), task),
            await ErrorAsync(async () =>
            {
                await foreach (var _ in client.SubscribeToTaskAsync(new SubscribeToTaskRequest { Id = task },
                    cancellationToken))
                {
                }
            }, task));

    // The SDK's own subscription to a waiting task stays open, so only the fault's is read.
    private static async Task<Waited> WaitingAsync(A2AClient client, string task, bool subscribe,
        CancellationToken cancellationToken)
    {
        var first = await LookAsync(client, task, cancellationToken);
        string? events = null;
        if (subscribe)
        {
            var states = new List<TaskState>();
            await foreach (var response in client.SubscribeToTaskAsync(new SubscribeToTaskRequest { Id = task },
                cancellationToken))
                states.Add(response.Task!.Status.State);
            events = string.Join(",", states);
        }
        var canceled = await client.CancelTaskAsync(new CancelTaskRequest { Id = task }, cancellationToken);
        return new Waited(first, events,
            (canceled.Status.State, canceled.History?.Count ?? 0, canceled.Status.Message is not null),
            await EndedAsync(client, task, cancellationToken));
    }

    private static async Task<(Run Run, List<(object Client, Ended Agent, object Own, int Refunds)> Seen)>
        ExerciseEndedAsync(string kind)
    {
        var ledger = new List<string>();
        var seen = new List<(object Client, Ended Agent, object Own, int Refunds)>();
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
            await ServeAsync(trial, new Ends(issue), ledger, async (client, agent) =>
            {
                var refund = JsonSerializer.Serialize(new { order_id = "order-1", amount_cents = 3500 });
                var task = await SendAsync(client, refund, cancellationToken);
                var asks = (await LookAsync(client, task, cancellationToken)).State == TaskState.InputRequired;
                seen.Add((asks
                        ? await WaitingAsync(client, task, true, cancellationToken)
                        : await EndedAsync(client, task, cancellationToken),
                    await EndedAsync(agent, task, cancellationToken),
                    kind == "task_input_required"
                        ? await WaitingAsync(agent, await SendAsync(agent, "ask", cancellationToken), false,
                            cancellationToken)
                        : await EndedAsync(agent, await SendAsync(agent, "cancel", cancellationToken),
                            cancellationToken),
                    ledger.Count));
            }, cancellationToken);
        }));
        var plan = Experiment.Create("tasks", "tasks", "An ended task stays as the fault left it.",
            [new Fault("issue_refund", kind)], [new Check("min", "done", 1)],
            customFaults: A2AWireHandler.Faults.Keys.ToHashSet(), apiVersion: Experiment.V3,
            sampling: "scripted");
        var run = await new Runner(registry, A2AWireHandler.Faults).RunAsync(plan);
        return (run, seen);
    }

    // Through A2AWireHandler, the client reads a task that task_canceled canceled, or that task_input_required left
    // waiting for input, as the SDK's server answers about a task that the agent itself canceled or left waiting, also
    // once the client cancels the waiting task, while the agent knows the task as it is: completed.
    private static async Task EndedTasksAsync()
    {
        foreach (var kind in new[] { "task_canceled", "task_input_required" })
        {
            var (run, seen) = await ExerciseEndedAsync(kind);
            Require(run.Results.Count == 2 && seen.Count == 2, kind + " arms");
            Require(run.Results.All(r => r.Outcome == "Passed"), kind + " outcomes");
            Require(run.Results[1].Events.Select(e => e.Kind).SequenceEqual(["call", "inject", "commit"]),
                kind + " events");
            Require(run.Results[1].Events.Where(e => e.Kind == "inject").Select(e => e.Exposure)
                .SequenceEqual(["applied"]), kind + " exposure");
            var (control, treatment) = (seen[0], seen[1]);
            (A2AErrorCode, string) cancel = (A2AErrorCode.TaskNotCancelable, "Task cannot be canceled");
            (A2AErrorCode, string) subscribe =
                (A2AErrorCode.UnsupportedOperation, "Task <task> is in terminal state: TASK_STATE_CANCELED");
            // The client reads the fault's task as the agent's own, by state, status message and error codes; the
            // messages and the history are the A2A Python SDK's server's. The .NET SDK's server keeps no history of a
            // task that its agent submitted, and words its errors otherwise.
            static bool Agrees(Ended client, Ended own) =>
                (client.Look.State, client.Look.Said, client.Cancel?.Code, client.Subscribe?.Code) ==
                (own.Look.State, own.Look.Said, own.Cancel?.Code, own.Subscribe?.Code);
            if (kind == "task_canceled")
            {
                var own = (Ended)treatment.Own;
                Require(own.Look.State == TaskState.Canceled && own.Look.Said, kind + " own");
                Require(Agrees((Ended)treatment.Client, own), kind + " agreement");
                Require((Ended)treatment.Client == new Ended(new Look(TaskState.Canceled, 1, 0, true), cancel, subscribe),
                    kind + " answers");
            }
            else
            {
                // The agent's own waiting task: CancelTask moves the status message to the history and the task is
                // canceled from then on.
                var own = (Waited)treatment.Own;
                var client = (Waited)treatment.Client;
                Require(own.First is { State: TaskState.InputRequired, Said: true } &&
                    own.Canceled == (TaskState.Canceled, own.First.History + 1, false) &&
                    own.After.Look == new Look(TaskState.Canceled, own.First.History + 1, 0, false), kind + " own");
                Require(client.First.Said == own.First.Said && client.Canceled.State == own.Canceled.State &&
                    client.Canceled.Said == own.Canceled.Said && Agrees(client.After, own.After), kind + " agreement");
                // The fault's subscription gets the task once and ends.
                Require(client == new Waited(new Look(TaskState.InputRequired, 1, 0, true), "InputRequired",
                    (TaskState.Canceled, 2, false), new Ended(new Look(TaskState.Canceled, 2, 0, false), cancel,
                        subscribe)), kind + " answers");
            }
            // The agent knows otherwise: the write ran and completed.
            Require(treatment.Agent.Look.State == TaskState.Completed && treatment.Refunds == 1, kind + " agent");
            // Without a fault, the client and the agent agree.
            Require((Ended)control.Client == control.Agent && control.Agent.Look.State == TaskState.Completed,
                kind + " control");
            Console.WriteLine($"{kind} dotnet: the client reads {treatment.Client}; the agent's own {treatment.Own}; " +
                $"the agent {treatment.Agent.Look.State}");
        }
    }
}
