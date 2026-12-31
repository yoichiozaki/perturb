using System.Collections.Concurrent;
using System.Collections.Frozen;
using System.Globalization;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using static Perturb.Adapters.Wire;

namespace Perturb.Adapters;

/// <summary>
/// Faults on the HTTP traffic of a Model Context Protocol client that reaches its server over Streamable HTTP: every
/// <c>tools/call</c> request the client sends becomes an invocation of the tool's operation, so the client's own
/// transport, session and error handling run. It is the C# counterpart of Python's
/// <c>perturb.adapters.mcp.WireTransport</c> and needs no MCP package.
/// </summary>
/// <remarks>
/// The operation is the tool's name, registered as the tool adapters require: from <see cref="McpTools.Operations(JsonElement, IReadOnlyDictionary{string, OperationKind}?)"/>,
/// with a commit probe for every <see cref="OperationKind.Write"/> and fixtures only for reads. A call to an
/// unregistered tool, or in a JSON-RPC batch, ends the arm as Infrastructure Error. Every other request, response and
/// stream passes unobserved. A tool call's response is read whole before it is returned, so a write's commit probe runs
/// after the server has answered. A request is read as both SDKs read it: a POST whose body is UTF-8 without a byte
/// order mark, any byte that is not UTF-8 standing for a lone surrogate, JSON without NaN or Infinity, nested at most 64
/// arrays and objects deep, the last value of a repeated property counting in the place of its first, as a fixture also
/// gets the arguments. Any other body passes unobserved. A tool call that both
/// SDKs could not write back, one with a string that is not Unicode text, an integer of more than 4300 digits or a
/// number past the largest double, counting the values that a repeated property hides, ends the arm as Infrastructure
/// Error too. <c>fail</c>, and any custom kind that fails, does not send the request and answers
/// 500, as a failing server or gateway does. <c>timeout</c> does not send it and throws
/// <see cref="TaskCanceledException"/> with an inner <see cref="TimeoutException"/>, the shape
/// <see cref="HttpClient"/> uses for its own timeout. <c>response_loss</c> sends it and, after the write commits, throws
/// <see cref="HttpRequestException"/> with <see cref="HttpRequestError.ResponseEnded"/>, as when the connection drops
/// before the response. <c>delay</c> waits and then sends it. <c>replace</c> does not send it and answers with a tool
/// result: a fixture's answer that is a <see cref="JsonObject"/> is the <c>CallToolResult</c> itself, in the server's
/// own shape, including any structured content its output schema requires; any other answer, or the fault's label
/// without a fixture, is its single text content, a string as it is and other values as compact JSON; under protocol version 2026-07-28
/// or later the result also states <c>resultType: complete</c>. <c>session_lost</c>, enabled by <see cref="Faults"/>,
/// sends the request, so the server runs the call, and answers 404, as a server answers a session it no longer knows:
/// a client of the session-based protocol reads that its session ended. When the request named a session, one
/// <c>Mcp-Session-Id</c> field of visible ASCII, the session stays lost once the 404 is recorded applied: every later
/// request with that id to the same endpoint, whatever its method, is answered 404 without being read, sent or
/// recorded, so a client must start a new session. An event stream that the client opened before stays open.
/// <c>rpc_error</c>, enabled by <see cref="Faults"/> too, sends the request, so the server runs the call and a write
/// commits, and then swaps the server's JSON-RPC result for an internal error (code -32603) with the request's id: the
/// whole body of a JSON answer, or the data of the first JSON-RPC response of an event stream, the other events kept.
/// It is applied only when the server answered a result; a status outside 2xx, an error the server answered, a stream
/// without a response and a replaced read pass unchanged, and a 2xx answer that is neither JSON nor an event stream
/// ends the arm as Infrastructure Error.
/// </remarks>
public sealed class McpWireHandler : DelegatingHandler
{
    private const string SessionLost = "session_lost";

    private const string RpcError = "rpc_error";

    private const string SessionHeader = "Mcp-Session-Id";

    // The first protocol version whose results state their type.
    private const string ResultTypes = "2026-07-28";

    private static readonly FrozenSet<string> Offers = FrozenSet.Create(StringComparer.Ordinal, SessionLost, RpcError);

    // The tool call in flight in this async flow. The session_lost handler marks it with the injection's attempt and
    // rule, and the handler answers it after the server has run it; the rpc_error handler marks it likewise, and the
    // handler swaps the server's result for an error.
    private sealed class Call(string operation)
    {
        public string Operation { get; } = operation;

        public (int Attempt, int Rule)? Lost { get; set; }

        public (int Attempt, int Rule)? Erred { get; set; }

        public bool Replaced { get; set; }
    }

    private static readonly AsyncLocal<Call?> Calling = new();

    /// <summary>Pass to the <see cref="Runner"/>, with any others, to enable <c>session_lost</c> and
    /// <c>rpc_error</c>.</summary>
    public static IReadOnlyDictionary<string, FaultHandler> Faults { get; } = new Dictionary<string, FaultHandler>
    {
        [SessionLost] = FaultPhases.Phased(FaultPhase.Dispatch, Lose),
        [RpcError] = FaultPhases.Phased(FaultPhase.Response, Err),
    };

    private readonly Port port;
    private readonly IReadOnlyDictionary<string, Func<CancellationToken, ValueTask<object?>>> commits;
    private readonly IReadOnlyDictionary<string, Func<string, JsonElement, JsonNode?>> fixtures;
    private readonly string agent;

    // The sessions that session_lost ended, by endpoint and id.
    private readonly ConcurrentDictionary<(string Endpoint, string Id), byte> lost = new();

    /// <summary>
    /// Observe the tool calls that pass to <paramref name="inner"/>. A commit probe returns the current version of the
    /// system of record; a write commits only when that version changes during the call. A fixture answers a replaced
    /// read for the fault's label and the call's arguments.
    /// </summary>
    /// <exception cref="ArgumentException">A registered write has no commit probe, or a fixture names an operation
    /// that is not a read.</exception>
    public McpWireHandler(Trial trial, HttpMessageHandler inner,
        IReadOnlyDictionary<string, Func<CancellationToken, ValueTask<object?>>>? commits = null,
        IReadOnlyDictionary<string, Func<string, JsonElement, JsonNode?>>? fixtures = null, string agent = "agent")
        : base(inner)
    {
        ArgumentNullException.ThrowIfNull(trial);
        commits ??= new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>();
        fixtures ??= new Dictionary<string, Func<string, JsonElement, JsonNode?>>();
        var missing = trial.Operations.Where(o => o.Value == OperationKind.Write && !commits.ContainsKey(o.Key))
            .Select(o => o.Key).Order(StringComparer.Ordinal).ToArray();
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
            "McpWireHandler supports asynchronous requests only; use SendAsync."));

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        var named = SessionOf(request);
        // A session that a fault ended stays lost: the request is not read, sent or recorded.
        if (named is { } stale && lost.ContainsKey(stale))
            return new HttpResponseMessage(HttpStatusCode.NotFound) { RequestMessage = request };
        var call = await ToolCallAsync(request, cancellationToken).ConfigureAwait(false);
        if (call is null) return await base.SendAsync(request, cancellationToken).ConfigureAwait(false);
        var (id, name, arguments, shape) = call.Value;
        if (shape == Shape.Batch)
            throw port.Defect(new InvalidOperationException("A JSON-RPC batch that calls a tool is not supported."));
        if (shape == Shape.Unwritable)
            throw port.Defect(new InvalidOperationException(
                "An MCP tool call must hold only Unicode text, integers of at most 4300 digits and finite numbers, " +
                "which both SDKs can write back; this one does not."));
        if (!port.Operations.TryGetValue(name, out var kind))
            throw port.Defect(new InvalidOperationException($"Register MCP tool '{name}' with the Perturb scenario."));
        var flight = new Call(name);
        Calling.Value = flight;
        HttpResponseMessage response;
        try
        {
            try
            {
                response = await DispatchAsync(request, id, name, kind, arguments, named, cancellationToken)
                    .ConfigureAwait(false);
            }
            catch (Exception error) when ((flight.Lost is not null || flight.Erred is not null) &&
                !Port.Interrupted(error, cancellationToken))
            {
                // A later rule or the exchange ended the call before the 404 or the error. A stop or a cancellation
                // leaves it unknown.
                if (flight.Erred is { } unsent) port.Expose(unsent.Attempt, unsent.Rule, false);
                if (flight.Lost is not { } lost) throw;
                port.Expose(lost.Attempt, lost.Rule, false);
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
        if (flight.Lost is { } reported)
        {
            response.Dispose();
            // The answer is built before the injection is recorded applied, and the session is lost from then on. The
            // server's answer, and any error in its place, never reaches the client.
            var gone = new HttpResponseMessage(HttpStatusCode.NotFound) { RequestMessage = request };
            port.Expose(reported.Attempt, reported.Rule, true);
            if (flight.Erred is { } unseen) port.Expose(unseen.Attempt, unseen.Rule, false);
            if (named is { } ended) lost.TryAdd(ended, 0);
            return gone;
        }
        if (flight.Erred is not { } erred) return response;
        if (flight.Replaced)
        {
            // A replaced read never reached the server.
            port.Expose(erred.Attempt, erred.Rule, false);
            return response;
        }
        HttpResponseMessage answer;
        bool applied;
        try
        {
            (answer, applied) = await ErroredAsync(request, id, response, cancellationToken).ConfigureAwait(false);
        }
        catch (FormatException error)
        {
            response.Dispose();
            throw port.Defect(new InvalidOperationException(
                $"Fault kind 'rpc_error' cannot read this answer: {error.Message}"));
        }
        port.Expose(erred.Attempt, erred.Rule, applied);
        return answer;
    }

    // The endpoint and session that a request names: one Mcp-Session-Id field, whatever the case of its name, among
    // the request's headers and its content's, which go out with them, whose value without the spaces and tabs around
    // it is visible ASCII, as the protocol requires of a session id. Two fields, even alike, or any other value name
    // no session.
    private static (string Endpoint, string Id)? SessionOf(HttpRequestMessage request)
    {
        if (request.RequestUri is not { IsAbsoluteUri: true } uri ||
            (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps))
            return null;
        var values = new List<string>(1);
        if (request.Headers.NonValidated.TryGetValues(SessionHeader, out var fields)) values.AddRange(fields);
        if (request.Content is { } content && content.Headers.NonValidated.TryGetValues(SessionHeader, out var more))
            values.AddRange(more);
        if (values.Count != 1) return null;
        var value = values[0].Trim(' ', '\t');
        if (value.Length == 0 || value.Any(c => c < '!' || c > '~')) return null;
        return Endpoint(uri) is { } endpoint ? (endpoint, value) : null;
    }

    private async Task<HttpResponseMessage> DispatchAsync(HttpRequestMessage request, JsonElement id, string name,
        OperationKind kind, JsonElement arguments, (string Endpoint, string Id)? named, CancellationToken cancellationToken)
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
            return response;
        }

        switch (kind)
        {
            case OperationKind.Write:
                var probe = commits[name];
                HttpResponseMessage? captured = null;
                // Set once the call ended. A late injection's request runs after that, when the client stopped waiting
                // and may have disposed its request, so it goes as a copy taken now.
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
                                ? await CompleteAsync(copy, named, token).ConfigureAwait(false)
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
                return await port.ReadAsync(name, Send, label =>
                {
                    var answer = Answer(request, id,
                        fixture is null ? JsonValue.Create(label) : fixture(label, arguments));
                    if (Calling.Value is { } flight) flight.Replaced = true;
                    return answer;
                }, agent, Offers, cancellationToken).ConfigureAwait(false);
            default:
                return await port.CallAsync(name, Send, agent, Offers, cancellationToken).ConfigureAwait(false);
        }
    }

    // A tool call that a late injection held, sent after its call ended (ADR 0064): a copy, through the inner handler,
    // read whole. A session that session_lost ended stays lost, so a copy that names it is answered 404 without being
    // sent.
    private async Task<HttpResponseMessage> CompleteAsync(Func<HttpRequestMessage> copy,
        (string Endpoint, string Id)? named, CancellationToken token)
    {
        if (named is { } session && lost.ContainsKey(session)) return new HttpResponseMessage(HttpStatusCode.NotFound);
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

    private static Call Flight(FaultContext context)
    {
        var call = Calling.Value;
        if (call is null || call.Operation != context.Fault.Operation)
            throw new InvalidOperationException($"Fault kind '{context.Fault.Kind}' acts on an MCP tool call over " +
                $"HTTP, so '{context.Fault.Operation}' must be a tool called through a McpWireHandler.");
        return call;
    }

    private static ValueTask<FaultEffect> Lose(FaultContext context, CancellationToken cancellationToken)
    {
        Flight(context).Lost = (context.Attempt, context.Rule);
        return ValueTask.FromResult(FaultEffect.Continue);
    }

    private static ValueTask<FaultEffect> Err(FaultContext context, CancellationToken cancellationToken)
    {
        Flight(context).Erred = (context.Attempt, context.Rule);
        return ValueTask.FromResult(FaultEffect.Continue);
    }

    // The id, tool name and arguments of a tools/call request, or null; the shape marks a batch that calls a tool, or a
    // tool call that both SDKs could not write back in an answer. The body is read as Python's adapter reads it: UTF-8
    // without a byte order mark, at most Depth deep, the last value of a repeated property counting.
    private static async Task<(JsonElement Id, string Name, JsonElement Arguments, Shape Shape)?> ToolCallAsync(
        HttpRequestMessage request, CancellationToken cancellationToken)
    {
        if (await BodyAsync(request, cancellationToken).ConfigureAwait(false) is not { } message) return null;
        if (message.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in message.EnumerateArray())
                if (MethodOf(item) == "tools/call") return (default, "", default, Shape.Batch);
            return null;
        }
        if (MethodOf(message) != "tools/call" || !Find(message, "id", out var id)) return null;
        if (!Find(message, "params", out var parameters) || parameters.ValueKind != JsonValueKind.Object ||
            !Find(parameters, "name", out var name) || name.ValueKind != JsonValueKind.String)
            return null;
        if (!Writable(message)) return (default, "", default, Shape.Unwritable);
        var arguments = Find(parameters, "arguments", out var given) && given.ValueKind == JsonValueKind.Object
            ? Element(given)
            : EmptyObject;
        return (id, name.GetString()!, arguments, Shape.Call);
    }

    private enum Shape
    {
        Call,
        Batch,
        Unwritable,
    }

    private static HttpResponseMessage Answer(HttpRequestMessage request, JsonElement id, JsonNode? answer)
    {
        var result = answer is JsonObject node
            ? (JsonObject)node.DeepClone()
            : new JsonObject
            {
                ["content"] = new JsonArray(new JsonObject
                {
                    ["type"] = "text",
                    ["text"] = answer is JsonValue value && value.TryGetValue<string>(out var text)
                        ? text
                        : answer?.ToJsonString() ?? "null",
                }),
            };
        if (request.Headers.TryGetValues("MCP-Protocol-Version", out var versions) &&
            string.CompareOrdinal(versions.FirstOrDefault(), ResultTypes) >= 0 && !result.ContainsKey("resultType"))
            result["resultType"] = "complete";
        var reply = new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = Node(id),
            ["result"] = result,
        };
        return new HttpResponseMessage(HttpStatusCode.OK)
        {
            RequestMessage = request,
            Content = new StringContent(reply.ToJsonString(), Encoding.UTF8, "application/json"),
        };
    }

    // What rpc_error answers in place of the server's result: JSON-RPC's internal error, with the id of the request.
    private const string RpcErrorMessage = "Perturb injected rpc_error: the server failed after the tool ran";

    // An event of a stream: lines that are not empty, then an empty line.
    private static readonly Regex Event = new(@"((?:[^\r\n]+(?:\r\n|\r|\n))+)(?:\r\n|\r|\n)", RegexOptions.CultureInvariant);

    private static readonly Regex Line = new(@"[^\r\n]+", RegexOptions.CultureInvariant);

    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    // The answer with the server's JSON-RPC result swapped for the error, and whether it was swapped. A status outside
    // 2xx, an error the server answered, and a stream without a response pass unchanged; a 2xx answer that is neither a
    // JSON-RPC response as JSON nor an event stream throws FormatException.
    private static async Task<(HttpResponseMessage Answer, bool Applied)> ErroredAsync(HttpRequestMessage request,
        JsonElement id, HttpResponseMessage response, CancellationToken cancellationToken)
    {
        if ((int)response.StatusCode is < 200 or >= 300) return (response, false);
        var refusal = new JsonObject { ["jsonrpc"] = "2.0" };
        refusal["id"] = Node(id);
        refusal["error"] = new JsonObject { ["code"] = -32603, ["message"] = RpcErrorMessage };
        var error = refusal.ToJsonString(Relaxed);
        var media = response.Content.Headers.NonValidated.TryGetValues("Content-Type", out var types)
            ? string.Join(", ", types).Split(';')[0].Trim()
            : "";
        var content = await response.Content.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
        string body;
        if (string.Equals(media, "application/json", StringComparison.OrdinalIgnoreCase))
        {
            var reply = Decoded(content) is { } text ? Reply(text) : null;
            if (reply is null) throw new FormatException("the JSON answer is not a JSON-RPC response");
            if (reply == "error") return (response, false);
            body = error;
        }
        else if (string.Equals(media, "text/event-stream", StringComparison.OrdinalIgnoreCase))
        {
            var text = Decoded(content) ?? throw new FormatException("the event stream is not UTF-8");
            if (Swapped(text, error) is not { } swapped) return (response, false);
            body = swapped;
        }
        else throw new FormatException($"an answer of type '{(media.Length > 0 ? media : "none")}'");
        var answer = new HttpResponseMessage(response.StatusCode)
        {
            RequestMessage = request,
            Version = response.Version,
            ReasonPhrase = response.ReasonPhrase,
            Content = new ByteArrayContent(Encoding.UTF8.GetBytes(body)),
        };
        foreach (var header in response.Headers.NonValidated)
            answer.Headers.TryAddWithoutValidation(header.Key, header.Value);
        foreach (var header in response.Content.Headers.NonValidated)
            if (!string.Equals(header.Key, "Content-Length", StringComparison.OrdinalIgnoreCase))
                answer.Content.Headers.TryAddWithoutValidation(header.Key, header.Value);
        response.Dispose();
        return (answer, true);
    }

    private static readonly JsonSerializerOptions Relaxed =
        new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    private static string? Decoded(byte[] content)
    {
        try { return StrictUtf8.GetString(content); }
        catch (DecoderFallbackException) { return null; }
    }

    // Whether the JSON text is a JSON-RPC response with a result or an error: an object without method. Null for
    // anything else, as for a leading byte order mark, which Python's reader refuses too, or for nesting deeper than
    // Depth, as the A2A handler reads a remote agent's answer.
    private static string? Reply(string text)
    {
        if (text.StartsWith('\uFEFF')) return null;
        JsonElement message;
        try
        {
            using var document = JsonDocument.Parse(text, new JsonDocumentOptions { MaxDepth = Depth });
            message = document.RootElement.Clone();
        }
        catch (JsonException)
        {
            return null;
        }
        if (message.ValueKind != JsonValueKind.Object || Find(message, "method", out _)) return null;
        if (Find(message, "result", out _)) return "result";
        return Find(message, "error", out _) ? "error" : null;
    }

    // The event stream with the data of its first JSON-RPC response swapped for the error, or null when that response
    // is an error or the stream holds none. Events whose data is not a JSON-RPC response are kept as they are.
    private static string? Swapped(string text, string error)
    {
        var start = text.StartsWith('\uFEFF') ? 1 : 0;
        for (var match = Event.Match(text, start); match.Success; match = match.NextMatch())
        {
            var lines = Line.Matches(match.Groups[1].Value).Select(m => m.Value).ToList();
            var data = lines.Where(IsData).Select(l => l[5..]).Select(d => d.StartsWith(' ') ? d[1..] : d).ToList();
            var reply = data.Count > 0 ? Reply(string.Join('\n', data)) : null;
            if (reply is null) continue;
            if (reply == "error") return null;
            List<string> kept = [];
            var placed = false;
            foreach (var line in lines)
            {
                if (IsData(line))
                {
                    if (!placed) kept.Add("data: " + error);
                    placed = true;
                }
                else kept.Add(line);
            }
            var group = match.Groups[1];
            return text[..match.Index] + string.Join('\n', kept) + "\n" + text[(group.Index + group.Length)..];
        }
        return null;
    }

    private static bool IsData(string line) => line == "data" || line.StartsWith("data:", StringComparison.Ordinal);
}
