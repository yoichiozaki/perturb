using System.Collections.Frozen;
using System.Globalization;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using static Perturb.Adapters.Wire;

namespace Perturb.Adapters;

/// <summary>
/// Faults on the HTTP traffic of an Agent2Agent (A2A) client that delegates tasks to remote agents over JSON-RPC: every
/// message the client sends to a remote agent that the host names becomes an invocation of that agent's operation, so
/// the client's own error handling, and the framework's mapping of the reply to the model, meet the faults. It is the
/// C# counterpart of Python's <c>perturb.adapters.a2a.WireTransport</c> and needs no A2A package: it reads the
/// JSON-RPC binding of A2A protocol 1.0.
/// </summary>
/// <remarks>
/// The agents map the URL of each remote agent's JSON-RPC endpoint, as its agent card states it, to the operation that a
/// message to it invokes. A request reaches an agent when its scheme, port, host and path name the same endpoint,
/// computed by the same steps in both SDKs: a numeric host is the IPv4 address that <see cref="Uri"/> reads, an IPv6
/// address is canonical, a name is compared in its ASCII form in lower case, and the path is normalized as RFC 3986
/// section 6.2.2 says, without a trailing slash. An agent's host must be written in ASCII, an internationalized name
/// in Punycode, and an IPv6 address without a zone, and its URL may hold no space or control character; a request
/// whose host has a zone reaches no agent. Each operation
/// must be registered, a <see cref="OperationKind.Write"/> needs a commit probe, and fixtures answer only reads. A message is
/// a <c>SendMessage</c> or <c>SendStreamingMessage</c> request of protocol 1.0. A message of protocol 0.3, a JSON-RPC
/// batch with a message, or a message request that both SDKs could not write back in an answer (a lone surrogate, an
/// integer of more than 4300 digits or a number beyond a double) to one of the agents ends the arm as Infrastructure
/// Error. A request nested more than 64 arrays and objects deep is not read. Every other request, response and
/// stream passes unobserved, including the agent card and the task methods, except for a task that a fault failed
/// (below). A message's response, including the whole
/// event stream of a streaming message, is read before it is returned, so a write's commit probe runs after the remote
/// agent has answered. <c>fail</c>, and any custom kind that fails, does not send the message and answers 500, as a
/// failing agent or gateway does. <c>timeout</c> does not send it and throws <see cref="TaskCanceledException"/> with an
/// inner <see cref="TimeoutException"/>, the shape <see cref="HttpClient"/> uses for its own timeout.
/// <c>response_loss</c> sends it and, after the write commits, throws <see cref="HttpRequestException"/> with
/// <see cref="HttpRequestError.ResponseEnded"/>, as when the connection drops before the response. <c>delay</c> waits
/// and then sends it. <c>replace</c> does not send it and answers with a message from the agent: a fixture's answer that
/// is a <see cref="JsonObject"/> is the JSON-RPC result itself, <c>{"message": ...}</c> or <c>{"task": ...}</c>; any
/// other answer, or the fault's label without a fixture, is the single text part of the agent's message, a string as it
/// is and other values as compact JSON. <c>task_failed</c>, enabled by <see cref="Faults"/>, does not send the message
/// and answers that the agent failed the task: a task in <c>TASK_STATE_FAILED</c> whose status message says
/// <c>Perturb injected task_failed</c> and whose history holds the message, as the A2A Python SDK's server reports a
/// failed task. <c>task_failed_after_commit</c>, also enabled by <see cref="Faults"/>, acts in the response phase: it
/// sends the message, so the remote agent runs it and a write commits, and then answers in the same shape that the
/// agent failed the task, with the task and context ids of the agent's own answer, saying
/// <c>Perturb injected task_failed_after_commit</c>. It is applied only when the agent answered with a JSON-RPC result,
/// every event of a stream being one, nested at most 64 arrays and objects deep; an id in it that is not a non-empty
/// string of Unicode text is skipped. It is ineffective, and the agent's answer reaches the client unchanged, when the
/// message was not sent, the agent answered anything else, or a later rule or the exchange ended the call. A streaming
/// message gets either failed task as a stream of one event. <c>task_canceled</c> and <c>task_input_required</c>,
/// enabled by <see cref="Faults"/> too, act as <c>task_failed_after_commit</c> does but answer the agent's own task in
/// <c>TASK_STATE_CANCELED</c> or <c>TASK_STATE_INPUT_REQUIRED</c>, whose status message says
/// <c>Perturb injected &lt;kind&gt;</c>.
/// <para>The handler keeps each task that a fault answered, so that the agent's answers about it agree with the
/// fault. A <c>GetTask</c>, <c>CancelTask</c> or <c>SubscribeToTask</c> request of protocol 1.0 for that task id, to
/// the same agent, is not sent and is answered as the A2A Python SDK's server answers about a task in that state:
/// <c>GetTask</c> with the task, without its history when the request's <c>historyLength</c> is 0. For a failed or
/// canceled task, which is terminal, <c>CancelTask</c> gets the JSON-RPC error -32002, <c>Task cannot be
/// canceled</c>, and <c>SubscribeToTask</c> the JSON-RPC error -32004, <c>Task &lt;id&gt; is in terminal state:
/// &lt;state&gt;</c>. For a task that requires input, <c>CancelTask</c> gets the task in <c>TASK_STATE_CANCELED</c>,
/// as the SDK's server answers when the agent cancels it without a message: the status message moves to the end of
/// the history and the status has none. The task stays canceled from then on. <c>SubscribeToTask</c> gets a stream of
/// one event, the task, which ends there, where the SDK's server keeps it open for updates that a fault never makes.
/// These answers are not invocations and record nothing. A <c>GetTask</c> whose
/// <c>historyLength</c> is not an integer from 0 to 2^31 - 1, and a request read as a message request would not be,
/// passes to the agent.</para>
/// </remarks>
public sealed class A2AWireHandler : DelegatingHandler
{
    private const string TaskFailed = "task_failed";
    private const string AfterCommit = "task_failed_after_commit";
    private const string Canceled = "task_canceled";
    private const string Input = "task_input_required";
    private const string Streaming = "SendStreamingMessage";
    private const string Subscribe = "SubscribeToTask";

    // The state of a task that waits for input, and the state that canceling it gives.
    private const string Waiting = "TASK_STATE_INPUT_REQUIRED";
    private const string Ended = "TASK_STATE_CANCELED";

    // The state of the agent's own task that each kind acting after the agent answered gives it.
    private static readonly FrozenDictionary<string, string> States = new Dictionary<string, string>
    {
        [AfterCommit] = "TASK_STATE_FAILED",
        [Canceled] = "TASK_STATE_CANCELED",
        [Input] = "TASK_STATE_INPUT_REQUIRED",
    }.ToFrozenDictionary(StringComparer.Ordinal);

    private static readonly FrozenSet<string> Offers =
        FrozenSet.Create(StringComparer.Ordinal, TaskFailed, AfterCommit, Canceled, Input);
    private static readonly FrozenSet<string> Sends = FrozenSet.Create(StringComparer.Ordinal, "SendMessage", Streaming);
    private static readonly FrozenSet<string> Legacy = FrozenSet.Create(StringComparer.Ordinal, "message/send", "message/stream");

    // The methods that ask a remote agent about a task, in protocol 1.0.
    private static readonly FrozenSet<string> TaskMethods =
        FrozenSet.Create(StringComparer.Ordinal, "GetTask", "CancelTask", "SubscribeToTask");

    // The members of an answer's results that name its task and context, with the member that holds the task id.
    private static readonly (string Key, string Field)[] Named =
        [("task", "id"), ("message", "taskId"), ("statusUpdate", "taskId"), ("artifactUpdate", "taskId")];

    // The message in flight in this async flow. The task_failed handlers check it; the kinds that act after the agent
    // answered mark it with the injection's attempt and rule and the state they give the task, and the handler answers
    // it after the remote agent has.
    private sealed class Call(string operation)
    {
        public string Operation { get; } = operation;

        public (int Attempt, int Rule)? After { get; set; }

        public string State { get; set; } = "";

        public bool Sent { get; set; }
    }

    private static readonly AsyncLocal<Call?> Calling = new();

    /// <summary>Pass to the <see cref="Runner"/>, with any others, to enable <c>task_failed</c>,
    /// <c>task_failed_after_commit</c>, <c>task_canceled</c> and <c>task_input_required</c>.</summary>
    public static IReadOnlyDictionary<string, FaultHandler> Faults { get; } = new Dictionary<string, FaultHandler>
    {
        [TaskFailed] = FailTask,
        [AfterCommit] = After(AfterCommit),
        [Canceled] = After(Canceled),
        [Input] = After(Input),
    };

    private readonly Port port;
    private readonly Dictionary<string, string> endpoints = new(StringComparer.Ordinal);
    private readonly IReadOnlyDictionary<string, Func<CancellationToken, ValueTask<object?>>> commits;
    private readonly IReadOnlyDictionary<string, Func<string, JsonElement, JsonNode?>> fixtures;
    private readonly string agent;

    // The tasks that a fault answered, by agent and task id.
    private readonly System.Collections.Concurrent.ConcurrentDictionary<(string Endpoint, string Task), JsonObject> tasks =
        new();

    /// <summary>
    /// Observe the messages that pass to <paramref name="inner"/> for <paramref name="agents"/>, which map each remote
    /// agent's URL to its operation. A commit probe returns the current version of the system of record; a write
    /// commits only when that version changes during the message. A fixture answers a replaced read for the fault's
    /// label and the A2A message that was sent.
    /// </summary>
    /// <exception cref="ArgumentException">No agent is named, an agent's URL is not an absolute http or https URL whose
    /// host is written in ASCII without an IPv6 zone, or holds a space or control character, or is named twice, an agent's operation is not registered, an
    /// observed write has no commit probe, or a fixture names an operation that is not a read.</exception>
    public A2AWireHandler(Trial trial, HttpMessageHandler inner, IReadOnlyDictionary<string, string> agents,
        IReadOnlyDictionary<string, Func<CancellationToken, ValueTask<object?>>>? commits = null,
        IReadOnlyDictionary<string, Func<string, JsonElement, JsonNode?>>? fixtures = null, string agent = "agent")
        : base(inner)
    {
        ArgumentNullException.ThrowIfNull(trial);
        ArgumentNullException.ThrowIfNull(agents);
        commits ??= new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>();
        fixtures ??= new Dictionary<string, Func<string, JsonElement, JsonNode?>>();
        if (agents.Count == 0) throw new ArgumentException("Name at least one A2A agent and its operation.", nameof(agents));
        foreach (var (url, operation) in agents)
        {
            // Uri trims or escapes a space or control character that Python's urlsplit keeps or strips, so an
            // agent's URL may hold none.
            if (url.Any(c => c <= ' ' || c == '\x7f') || !Uri.TryCreate(url, UriKind.Absolute, out var uri) ||
                (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps) ||
                !Ascii.IsValid(uri.Host) || Endpoint(uri) is not { } key)
                throw new ArgumentException("An A2A agent needs an absolute http or https URL without spaces or " +
                    $"control characters, whose host is written in ASCII without an IPv6 zone, not '{url}'.",
                    nameof(agents));
            if (!endpoints.TryAdd(key, operation))
                throw new ArgumentException($"A2A agent '{url}' is named twice.", nameof(agents));
            if (!trial.Operations.ContainsKey(operation))
                throw new ArgumentException($"A2A agent '{url}' invokes '{operation}', which is not registered.", nameof(agents));
        }
        var missing = endpoints.Values.Distinct(StringComparer.Ordinal)
            .Where(o => trial.Operations[o] == OperationKind.Write && !commits.ContainsKey(o))
            .Order(StringComparer.Ordinal).ToArray();
        if (missing.Length > 0)
            throw new ArgumentException($"Provide a commit probe for {string.Join(", ", missing)}.", nameof(commits));
        foreach (var name in fixtures.Keys.Order(StringComparer.Ordinal))
        {
            if (!trial.Operations.TryGetValue(name, out var kind))
                throw new ArgumentException($"A fixture needs a Read operation; '{name}' is not registered.", nameof(fixtures));
            if (kind != OperationKind.Read)
                throw new ArgumentException($"A fixture needs a Read operation; '{name}' is a {kind}.", nameof(fixtures));
        }
        port = new Port(trial);
        this.commits = commits;
        this.fixtures = fixtures;
        this.agent = Experiment.ValidateLabel(agent);
    }

    protected override HttpResponseMessage Send(HttpRequestMessage request, CancellationToken cancellationToken) =>
        throw port.Defect(new InvalidOperationException(
            "A2AWireHandler supports asynchronous requests only; use SendAsync."));

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        if (request.RequestUri is not { IsAbsoluteUri: true } uri || Endpoint(uri) is not { } endpoint ||
            !endpoints.TryGetValue(endpoint, out var name))
            return await base.SendAsync(request, cancellationToken).ConfigureAwait(false);
        if (await TaskRequestAsync(request, cancellationToken).ConfigureAwait(false) is { } asked)
        {
            if (!tasks.TryGetValue((endpoint, asked.Task), out var task))
                return await base.SendAsync(request, cancellationToken).ConfigureAwait(false);
            if (asked.Method == "CancelTask" && (string?)task["status"]!["state"] == Waiting)
            {
                // As the SDK's server cancels a waiting task whose executor cancels it without a message.
                var canceled = (JsonObject)task.DeepClone();
                var status = canceled["status"]!.AsObject();
                var history = canceled["history"]!.AsArray();
                history.Add(status["message"]!.DeepClone());
                canceled["status"] = new JsonObject { ["state"] = Ended };
                tasks[(endpoint, asked.Task)] = canceled;
                return Reply(request, asked.Id, asked.Method, (JsonObject)canceled.DeepClone());
            }
            return About(request, asked.Id, asked.Method, task, asked.History);
        }
        var found = await MessageAsync(request, cancellationToken).ConfigureAwait(false);
        if (found is null) return await base.SendAsync(request, cancellationToken).ConfigureAwait(false);
        var (id, method, message, shape) = found.Value;
        if (shape == Shape.Batch)
            throw port.Defect(new InvalidOperationException("A JSON-RPC batch that sends an A2A message is not supported."));
        if (shape == Shape.Legacy)
            throw port.Defect(new InvalidOperationException("A2A protocol 0.3 is not supported; send messages with " +
                "protocol 1.0's SendMessage or SendStreamingMessage."));
        if (shape == Shape.Unwritable)
            throw port.Defect(new InvalidOperationException(
                "An A2A message request must hold only Unicode text, integers of at most 4300 digits and finite " +
                "numbers, which both SDKs can write back; this one does not."));
        var flight = new Call(name);
        Calling.Value = flight;
        HttpResponseMessage response;
        try
        {
            try
            {
                response = await DispatchAsync(request, id, method, name, message, flight, cancellationToken)
                    .ConfigureAwait(false);
            }
            catch (Exception error) when (flight.After is { } after && !Port.Interrupted(error, cancellationToken))
            {
                // A later rule or the exchange ended the call before the task in its new state. A stop or a
                // cancellation leaves it unknown.
                port.Expose(after.Attempt, after.Rule, false);
                throw;
            }
        }
        catch (InjectedFault fault) when (fault.Kind == "timeout")
        {
            throw new TaskCanceledException("Perturb injected a request timeout.",
                new TimeoutException("Perturb injected a request timeout."));
        }
        catch (InjectedFault fault) when (fault.Kind == "response_loss")
        {
            throw new HttpRequestException(HttpRequestError.ResponseEnded,
                "Perturb injected response_loss: the connection closed before the response.");
        }
        catch (InjectedFault fault) when (fault.Kind == TaskFailed)
        {
            var result = TaskResult(message, TaskFailed, "TASK_STATE_FAILED");
            var reply = Reply(request, id, method, result);
            Remember(endpoint, result);
            return reply;
        }
        catch (InjectedFault fault)
        {
            return new HttpResponseMessage(HttpStatusCode.InternalServerError)
            {
                RequestMessage = request,
                Content = new StringContent($"Perturb injected {fault.Kind}", Encoding.UTF8, "text/plain"),
            };
        }
        finally
        {
            Calling.Value = null;
        }
        if (flight.After is not { } reported) return response;
        var ids = flight.Sent
            ? Remote(response, await response.Content.ReadAsByteArrayAsync(CancellationToken.None).ConfigureAwait(false))
            : null;
        if (ids is not { } remote)
        {
            port.Expose(reported.Attempt, reported.Rule, false);
            return response;
        }
        var answered = TaskResult(message, flight.State, States[flight.State], remote.Task, remote.Context);
        var replaced = Reply(request, id, method, answered);
        Remember(endpoint, answered);
        port.Expose(reported.Attempt, reported.Rule, true);
        response.Dispose();
        return replaced;
    }

    private async Task<HttpResponseMessage> DispatchAsync(HttpRequestMessage request, JsonElement id, string method,
        string name, JsonElement message, Call flight, CancellationToken cancellationToken)
    {
        async Task<HttpResponseMessage> Send(CancellationToken token)
        {
            var response = await base.SendAsync(request, token).ConfigureAwait(false);
            try
            {
                await response.Content.LoadIntoBufferAsync(token).ConfigureAwait(false);
            }
            catch
            {
                response.Dispose();
                throw;
            }
            flight.Sent = true;
            return response;
        }

        switch (port.Operations[name])
        {
            case OperationKind.Write:
                var probe = commits[name];
                HttpResponseMessage? captured = null;
                // Set once the call ended. A late injection's message is sent after that, when the client stopped
                // waiting and may have disposed its request, so it goes as a copy taken now.
                var ended = false;
                var copy = await DetachedAsync(request, cancellationToken).ConfigureAwait(false);
                try
                {
                    var result = await port.WriteAsync(name, async token =>
                    {
                        var held = ended;
                        var before = await ObserveAsync(probe, token).ConfigureAwait(false);
                        HttpResponseMessage response;
                        try
                        {
                            response = held
                                ? await CompleteAsync(copy, token).ConfigureAwait(false)
                                : await Send(token).ConfigureAwait(false);
                        }
                        catch (Exception error) when (error is not ExperimentStoppedException &&
                            !(error is OperationCanceledException && token.IsCancellationRequested))
                        {
                            return Receipt<HttpResponseMessage>.Failed(error,
                                await SettledAsync(probe, before, token).ConfigureAwait(false));
                        }
                        // Nobody receives a completion's answer.
                        if (held) response.Dispose();
                        else captured = response;
                        var after = await ObserveAsync(probe, token).ConfigureAwait(false);
                        bool committed;
                        try { committed = !Equals(before, after); }
                        catch (Exception error) { throw port.Defect(error); }
                        return new Receipt<HttpResponseMessage>(response, committed);
                    }, agent, Offers, cancellationToken).ConfigureAwait(false);
                    captured = null;
                    return result;
                }
                finally
                {
                    ended = true;
                    captured?.Dispose();
                }
            case OperationKind.Read:
                var fixture = fixtures.GetValueOrDefault(name);
                return await port.ReadAsync(name, Send, label => Reply(request, id, method,
                    Answer(message, fixture is null ? JsonValue.Create(label) : fixture(label, message))), agent,
                    Offers, cancellationToken).ConfigureAwait(false);
            default:
                return await port.CallAsync(name, Send, agent, Offers, cancellationToken).ConfigureAwait(false);
        }
    }

    // A message that a late injection held, sent after its call ended (ADR 0064): a copy, through the inner handler,
    // read whole.
    private async Task<HttpResponseMessage> CompleteAsync(Func<HttpRequestMessage> copy, CancellationToken token)
    {
        using var request = copy();
        var response = await base.SendAsync(request, token).ConfigureAwait(false);
        try
        {
            await response.Content.LoadIntoBufferAsync(token).ConfigureAwait(false);
        }
        catch
        {
            response.Dispose();
            throw;
        }
        return response;
    }

    private async ValueTask<object?> ObserveAsync(Func<CancellationToken, ValueTask<object?>> probe,
        CancellationToken token)
    {
        try { return await probe(token).ConfigureAwait(false); }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
        catch (ExperimentStoppedException) { throw; }
        catch (Exception error) { throw port.Defect(error); }
    }

    private static ValueTask<FaultEffect> FailTask(FaultContext context, CancellationToken cancellationToken)
    {
        Flight(context, TaskFailed);
        return ValueTask.FromResult(FaultEffect.Fail);
    }

    private static FaultHandler After(string kind) => FaultPhases.Phased(FaultPhase.Response, (context, _) =>
    {
        var flight = Flight(context, kind);
        flight.After = (context.Attempt, context.Rule);
        flight.State = kind;
        return ValueTask.FromResult(FaultEffect.Continue);
    });

    private static Call Flight(FaultContext context, string kind)
    {
        var call = Calling.Value;
        if (call is null || call.Operation != context.Fault.Operation)
            throw new InvalidOperationException($"Fault kind '{kind}' acts on a message to a remote A2A agent, so " +
                $"'{context.Fault.Operation}' must be the operation of an agent that an A2AWireHandler observes.");
        return call;
    }

    private enum Shape
    {
        Message,
        Batch,
        Legacy,
        Unwritable,
    }

    // The id, method and A2A message of a request that sends one, or null; the shape marks a batch, protocol 0.3, or a
    // request that both SDKs could not write back in an answer.
    private static async Task<(JsonElement Id, string Method, JsonElement Message, Shape Shape)?> MessageAsync(
        HttpRequestMessage request, CancellationToken cancellationToken)
    {
        if (await BodyAsync(request, cancellationToken).ConfigureAwait(false) is not { } root) return null;
        if (root.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in root.EnumerateArray())
                if (MethodOf(item) is { } m && (Sends.Contains(m) || Legacy.Contains(m)))
                    return (default, "", default, Shape.Batch);
            return null;
        }
        var method = MethodOf(root);
        if (method is not null && Legacy.Contains(method)) return (default, method, default, Shape.Legacy);
        if (method is null || !Sends.Contains(method) || !Find(root, "id", out var id)) return null;
        if (!Writable(root)) return (default, method, default, Shape.Unwritable);
        var message = Find(root, "params", out var parameters) && parameters.ValueKind == JsonValueKind.Object &&
            Find(parameters, "message", out var given) && given.ValueKind == JsonValueKind.Object
            ? Element(given)
            : EmptyObject;
        return (id, method, message, Shape.Message);
    }

    private void Remember(string endpoint, JsonObject result)
    {
        var task = (JsonObject)result["task"]!.DeepClone();
        tasks[(endpoint, (string)task["id"]!)] = task;
    }

    // The id, method, task id and history length of a request about a task, or null. Its JSON-RPC id must be one that
    // both SDKs can write back, its task id a non-empty string of Unicode text, and a GetTask's historyLength, when
    // stated, an integer from 0 to 2^31 - 1.
    private static async Task<(JsonElement Id, string Method, string Task, int? History)?> TaskRequestAsync(
        HttpRequestMessage request, CancellationToken cancellationToken)
    {
        if (await BodyAsync(request, cancellationToken).ConfigureAwait(false) is not { } root) return null;
        if (MethodOf(root) is not { } method || !TaskMethods.Contains(method) || !Find(root, "id", out var id) ||
            !Writable(root) || !Find(root, "params", out var parameters) ||
            parameters.ValueKind != JsonValueKind.Object || Text(parameters, "id") is not { } task)
            return null;
        if (method != "GetTask" || !Find(parameters, "historyLength", out var stated) ||
            stated.ValueKind == JsonValueKind.Null)
            return (id, method, task, null);
        return stated.ValueKind == JsonValueKind.Number && stated.TryGetInt32(out var history) && history >= 0
            ? (id, method, task, history)
            : null;
    }

    // What the A2A Python SDK's server answers about a task that a fault answered, other than the cancellation of one
    // that requires input. GetTask gets the task, without its history, which holds one message, when historyLength is
    // 0. A subscription to a task that requires input gets the task as a stream of one event; about a terminal task,
    // the others get the SDK's errors without their ErrorInfo data.
    private static HttpResponseMessage About(HttpRequestMessage request, JsonElement id, string method, JsonObject task,
        int? history)
    {
        var state = (string)task["status"]!["state"]!;
        var reply = new JsonObject { ["jsonrpc"] = "2.0", ["id"] = Node(id) };
        if (method == "GetTask")
        {
            var result = (JsonObject)task.DeepClone();
            if (history == 0) result.Remove("history");
            reply["result"] = result;
        }
        else if (method == Subscribe && state == Waiting)
        {
            return Reply(request, id, method, new JsonObject { ["task"] = task.DeepClone() });
        }
        else
        {
            reply["error"] = method == "CancelTask"
                ? new JsonObject { ["code"] = -32002, ["message"] = "Task cannot be canceled" }
                : new JsonObject
                {
                    ["code"] = -32004,
                    ["message"] = $"Task {(string)task["id"]!} is in terminal state: {state}",
                };
        }
        return new HttpResponseMessage(HttpStatusCode.OK)
        {
            RequestMessage = request,
            Content = new StringContent(reply.ToJsonString(), Encoding.UTF8, "application/json"),
        };
    }

    private static string NewId() => Guid.NewGuid().ToString("N");

    // A task or context id: a non-empty string of Unicode text. Reading a lone surrogate throws.
    private static string? Text(JsonElement message, string property)
    {
        if (!Find(message, property, out var value) || value.ValueKind != JsonValueKind.String) return null;
        try
        {
            return value.GetString() is { Length: > 0 } text ? text : null;
        }
        catch (InvalidOperationException)
        {
            return null;
        }
    }

    // The result of a replaced message: an object as it is, anything else as the text of the agent's message.
    private static JsonObject Answer(JsonElement message, JsonNode? answer)
    {
        if (answer is JsonObject result) return (JsonObject)result.DeepClone();
        var reply = new JsonObject
        {
            ["messageId"] = NewId(),
            ["role"] = "ROLE_AGENT",
            ["parts"] = new JsonArray(new JsonObject
            {
                ["text"] = answer is JsonValue value && value.TryGetValue<string>(out var text)
                    ? text
                    : answer?.ToJsonString() ?? "null",
            }),
        };
        if (Find(message, "contextId", out var context) && context.ValueKind == JsonValueKind.String)
            reply["contextId"] = context.GetString();
        return new JsonObject { ["message"] = reply };
    }

    // The result of a task that the agent left in the state: the agent's own task, else the message's, else a new one,
    // with the message in its history.
    private static JsonObject TaskResult(JsonElement message, string kind, string state, string? task = null,
        string? context = null)
    {
        task ??= Text(message, "taskId") ?? NewId();
        context ??= Text(message, "contextId") ?? NewId();
        var asked = (JsonObject)Node(message)!;
        asked["contextId"] = context;
        asked["taskId"] = task;
        return new JsonObject
        {
            ["task"] = new JsonObject
            {
                ["id"] = task,
                ["contextId"] = context,
                ["status"] = new JsonObject
                {
                    ["state"] = state,
                    ["message"] = new JsonObject
                    {
                        ["messageId"] = NewId(),
                        ["contextId"] = context,
                        ["taskId"] = task,
                        ["role"] = "ROLE_AGENT",
                        ["parts"] = new JsonArray(new JsonObject { ["text"] = $"Perturb injected {kind}" }),
                    },
                },
                ["history"] = new JsonArray(asked),
            },
        };
    }

    // The data of each server-sent event in the text. Lines end with CR, LF or CRLF, a blank line ends an event, an
    // event's data lines join with LF, and an event that the body leaves unterminated is dropped, as a client drops it.
    private static List<string> Events(string text)
    {
        var events = new List<string>();
        var data = new List<string>();
        var lines = text.Replace("\r\n", "\n", StringComparison.Ordinal).Replace('\r', '\n').Split('\n');
        foreach (var line in lines.AsSpan(0, lines.Length - 1))
        {
            if (line.Length == 0)
            {
                if (data.Count > 0) events.Add(string.Join('\n', data));
                data.Clear();
                continue;
            }
            var colon = line.IndexOf(':', StringComparison.Ordinal);
            if ((colon < 0 ? line : line[..colon]) != "data") continue;
            var value = colon < 0 ? "" : line[(colon + 1)..];
            data.Add(value.StartsWith(' ') ? value[1..] : value);
        }
        return events;
    }

    // The task and context ids of the agent's answer to a message, or null when the answer is not a JSON-RPC result:
    // a 200 response whose JSON body has a result, or whose event stream has at least one event and a result in every
    // event, nested at most Depth deep. An id that is not a non-empty string of Unicode text is skipped.
    private static (string? Task, string? Context)? Remote(HttpResponseMessage response, byte[] body)
    {
        if (response.StatusCode != HttpStatusCode.OK) return null;
        var text = Encoding.UTF8.GetString(body);
        if (text.StartsWith('\uFEFF')) text = text[1..];
        var stream = string.Equals(response.Content.Headers.ContentType?.MediaType, "text/event-stream",
            StringComparison.OrdinalIgnoreCase);
        var results = new List<JsonElement>();
        foreach (var item in stream ? Events(text) : [text])
        {
            JsonElement reply;
            try
            {
                using var document = JsonDocument.Parse(item, new JsonDocumentOptions { MaxDepth = Depth });
                reply = document.RootElement.Clone();
            }
            catch (JsonException)
            {
                return null;
            }
            if (reply.ValueKind != JsonValueKind.Object || !Find(reply, "result", out var result) ||
                Find(reply, "error", out _))
                return null;
            results.Add(result);
        }
        if (results.Count == 0) return null;
        string? task = null;
        string? context = null;
        foreach (var result in results)
        {
            if (result.ValueKind != JsonValueKind.Object) continue;
            foreach (var (key, field) in Named)
            {
                if (!Find(result, key, out var part) || part.ValueKind != JsonValueKind.Object) continue;
                task ??= Text(part, field);
                context ??= Text(part, "contextId");
            }
        }
        return (task, context);
    }

    // A JSON-RPC response with the result: a stream of one event for a streaming message or a subscription.
    private static HttpResponseMessage Reply(HttpRequestMessage request, JsonElement id, string method, JsonObject result)
    {
        var envelope = new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = Node(id),
            ["result"] = result,
        }.ToJsonString();
        return new HttpResponseMessage(HttpStatusCode.OK)
        {
            RequestMessage = request,
            Content = method is Streaming or Subscribe
                ? new StringContent($"data: {envelope}\n\n", Encoding.UTF8, "text/event-stream")
                : new StringContent(envelope, Encoding.UTF8, "application/json"),
        };
    }
}
