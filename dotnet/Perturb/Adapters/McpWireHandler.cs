using System.Collections.Concurrent;
using System.Collections.Frozen;
using System.Globalization;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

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
/// </remarks>
public sealed class McpWireHandler : DelegatingHandler
{
    private const string SessionLost = "session_lost";

    private const string SessionHeader = "Mcp-Session-Id";

    // The first protocol version whose results state their type.
    private const string ResultTypes = "2026-07-28";

    private static readonly FrozenSet<string> Offers = FrozenSet.Create(StringComparer.Ordinal, SessionLost);

    // The tool call in flight in this async flow. The session_lost handler marks it with the injection's attempt and
    // rule, and the handler answers it after the server has run it.
    private sealed class Call(string operation)
    {
        public string Operation { get; } = operation;

        public (int Attempt, int Rule)? Lost { get; set; }
    }

    private static readonly AsyncLocal<Call?> Calling = new();

    /// <summary>Pass to the <see cref="Runner"/>, with any others, to enable <c>session_lost</c>.</summary>
    public static IReadOnlyDictionary<string, FaultHandler> Faults { get; } = new Dictionary<string, FaultHandler>
    {
        [SessionLost] = FaultPhases.Phased(FaultPhase.Dispatch, Lose),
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
                response = await DispatchAsync(request, id, name, kind, arguments, cancellationToken).ConfigureAwait(false);
            }
            catch (Exception error) when (flight.Lost is { } lost && !Port.Interrupted(error, cancellationToken))
            {
                // A later rule or the exchange ended the call before the 404. A stop or a cancellation leaves it
                // unknown.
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
        if (flight.Lost is not { } reported) return response;
        response.Dispose();
        // The answer is built before the injection is recorded applied, and the session is lost from then on.
        var gone = new HttpResponseMessage(HttpStatusCode.NotFound) { RequestMessage = request };
        port.Expose(reported.Attempt, reported.Rule, true);
        if (named is { } ended) lost.TryAdd(ended, 0);
        return gone;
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

    private const string Unreserved = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~";

    private const string PathCharacters = Unreserved + "!$&'()*+,;=:@/";

    // A session belongs to its endpoint: the scheme, host, port and normalized path, computed by the same steps as in
    // Python, so that both agree on which URLs are one endpoint. The host is the ASCII name in lower case, the dotted
    // IPv4 address that Uri reads or the canonical IPv6 address; an IPv6 address with a zone names no endpoint.
    private static string? Endpoint(Uri uri)
    {
        string host;
        if (uri.HostNameType == UriHostNameType.IPv6)
        {
            if (uri.IdnHost.Contains('%', StringComparison.Ordinal)) return null;
            host = uri.Host;
        }
        else host = uri.IdnHost.ToLowerInvariant();
        return $"{uri.Scheme}://{host}:{uri.Port}{NormalizedPath(uri.AbsolutePath)}";
    }

    // A path normalized as RFC 3986 section 6.2.2 says: an escape of an unreserved character decoded and every other
    // escape in upper case, every other character outside the path's set escaped as UTF-8, and the dot segments
    // removed; then without a trailing slash.
    private static string NormalizedPath(string path)
    {
        var builder = new StringBuilder(path.Length);
        Span<byte> bytes = stackalloc byte[4];
        for (int i = 0; i < path.Length; i++)
        {
            var c = path[i];
            if (c == '%' && i + 2 < path.Length && char.IsAsciiHexDigit(path[i + 1]) &&
                char.IsAsciiHexDigit(path[i + 2]))
            {
                var decoded = (char)Convert.ToByte(path.Substring(i + 1, 2), 16);
                if (Unreserved.Contains(decoded, StringComparison.Ordinal)) builder.Append(decoded);
                else builder.Append('%').Append(char.ToUpperInvariant(path[i + 1])).Append(char.ToUpperInvariant(path[i + 2]));
                i += 2;
            }
            else if (PathCharacters.Contains(c, StringComparison.Ordinal)) builder.Append(c);
            else
            {
                // A code point as UTF-8, and a lone surrogate as the three bytes that Python's surrogatepass writes.
                int point = c;
                if (char.IsSurrogatePair(path, i)) point = char.ConvertToUtf32(path[i], path[++i]);
                var count = point < 0x80 ? 1 : point < 0x800 ? 2 : point < 0x10000 ? 3 : 4;
                for (int k = count - 1; k > 0; k--, point >>= 6) bytes[k] = (byte)(0x80 | (point & 0x3F));
                bytes[0] = (byte)((count == 1 ? 0 : (0xF00 >> count) & 0xFF) | point);
                foreach (var b in bytes[..count]) builder.Append('%').Append(b.ToString("X2", CultureInfo.InvariantCulture));
            }
        }
        return RemoveDotSegments(builder.ToString()).TrimEnd('/');
    }

    // RFC 3986 section 5.2.4.
    private static string RemoveDotSegments(string path)
    {
        var input = path;
        var output = new List<string>();
        while (input.Length > 0)
        {
            if (input.StartsWith("../", StringComparison.Ordinal)) input = input[3..];
            else if (input.StartsWith("./", StringComparison.Ordinal)) input = input[2..];
            else if (input.StartsWith("/./", StringComparison.Ordinal)) input = "/" + input[3..];
            else if (input == "/.") input = "/";
            else if (input.StartsWith("/../", StringComparison.Ordinal) || input == "/..")
            {
                input = "/" + input[(input == "/.." ? 3 : 4)..];
                if (output.Count > 0) output.RemoveAt(output.Count - 1);
            }
            else if (input is "." or "..") input = "";
            else
            {
                var end = input.IndexOf('/', input.StartsWith('/') ? 1 : 0);
                output.Add(end == -1 ? input : input[..end]);
                input = end == -1 ? "" : input[end..];
            }
        }
        return string.Concat(output);
    }
    private async Task<HttpResponseMessage> DispatchAsync(HttpRequestMessage request, JsonElement id, string name,
        OperationKind kind, JsonElement arguments, CancellationToken cancellationToken)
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
                try
                {
                    var result = await port.WriteAsync(name, async token =>
                    {
                        var before = await ObserveAsync(probe, token).ConfigureAwait(false);
                        HttpResponseMessage response;
                        try { response = await Send(token).ConfigureAwait(false); }
                        catch (Exception error) when (error is not ExperimentStoppedException &&
                            !(error is OperationCanceledException && token.IsCancellationRequested))
                        {
                            return Receipt<HttpResponseMessage>.Failed(error,
                                await SettledAsync(probe, before, token).ConfigureAwait(false));
                        }
                        captured = response;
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
                    captured?.Dispose();
                }
            case OperationKind.Read:
                var fixture = fixtures.GetValueOrDefault(name);
                return await port.ReadAsync(name, Send, label => Answer(request, id,
                    fixture is null ? JsonValue.Create(label) : fixture(label, arguments)), agent, Offers,
                    cancellationToken).ConfigureAwait(false);
            default:
                return await port.CallAsync(name, Send, agent, Offers, cancellationToken).ConfigureAwait(false);
        }
    }

    private async ValueTask<object?> ObserveAsync(Func<CancellationToken, ValueTask<object?>> probe,
        CancellationToken token)
    {
        try { return await probe(token).ConfigureAwait(false); }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
        catch (ExperimentStoppedException) { throw; }
        catch (Exception error) { throw port.Defect(error); }
    }

    // Whether a write whose request threw changed state, or null when the probe cannot tell.
    private static async ValueTask<bool?> SettledAsync(Func<CancellationToken, ValueTask<object?>> probe,
        object? before, CancellationToken token)
    {
        try { return !Equals(before, await probe(token).ConfigureAwait(false)); }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
        catch (ExperimentStoppedException) { throw; }
        catch (Exception) { return null; }
    }

    private static ValueTask<FaultEffect> Lose(FaultContext context, CancellationToken cancellationToken)
    {
        var call = Calling.Value;
        if (call is null || call.Operation != context.Fault.Operation)
            throw new InvalidOperationException("Fault kind 'session_lost' acts on an MCP tool call over HTTP, so " +
                $"'{context.Fault.Operation}' must be a tool called through a McpWireHandler.");
        call.Lost = (context.Attempt, context.Rule);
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

    // A request or answer nested deeper than this is not read, in either SDK, as in the A2A adapter.
    private const int Depth = 64;

    // The JSON body of a POST request, at most Depth deep, or null.
    private static async Task<JsonElement?> BodyAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        if (request.Method != HttpMethod.Post || request.Content is null) return null;
        var body = await request.Content.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            using var document = JsonDocument.Parse(body, new JsonDocumentOptions { MaxDepth = Depth });
            return document.RootElement.Clone();
        }
        catch (JsonException)
        {
            return null;
        }
    }

    private static readonly JsonElement EmptyObject = JsonDocument.Parse("{}").RootElement.Clone();

    private static string? MethodOf(JsonElement message)
    {
        if (message.ValueKind != JsonValueKind.Object || !Find(message, "method", out var method) ||
            method.ValueKind != JsonValueKind.String)
            return null;
        try
        {
            return method.GetString();
        }
        catch (InvalidOperationException)
        {
            // A method that is not Unicode text names nothing this adapter knows.
            return null;
        }
    }

    // The last value of the object's property of that name, as both SDKs read a repeated property. A name that is not
    // Unicode text, whose reading throws, is no name this adapter looks for; TryGetProperty throws when it meets one.
    private static bool Find(JsonElement item, string name, out JsonElement value)
    {
        value = default;
        var found = false;
        foreach (var property in item.EnumerateObject())
        {
            string text;
            try
            {
                text = property.Name;
            }
            catch (InvalidOperationException)
            {
                continue;
            }
            if (text != name) continue;
            value = property.Value;
            found = true;
        }
        return found;
    }

    // A JSON value of a request as a node, each repeated property with its last value in its first place, as both
    // SDKs read it. A node parsed from the text would keep every repetition, and throw when enumerated.
    private static JsonNode? Node(JsonElement value)
    {
        switch (value.ValueKind)
        {
            case JsonValueKind.Object:
                var node = new JsonObject();
                foreach (var property in value.EnumerateObject()) node[property.Name] = Node(property.Value);
                return node;
            case JsonValueKind.Array:
                return new JsonArray([.. value.EnumerateArray().Select(Node)]);
            default:
                return JsonValue.Create(value);
        }
    }

    // The value as a fixture reads it, with each repeated property's last value in its first place, as Python's
    // fixture gets it. The value is at most Depth deep.
    private static JsonElement Element(JsonElement value)
    {
        using var document = JsonDocument.Parse(Node(value)!.ToJsonString());
        return document.RootElement.Clone();
    }

    // Whether both SDKs can write the JSON back: every string and property name Unicode text, whose reading throws for
    // a lone surrogate, and every number one that Python reads exactly or finitely.
    private static bool Writable(JsonElement root)
    {
        var pending = new Stack<JsonElement>([root]);
        try
        {
            while (pending.TryPop(out var item))
            {
                if (item.ValueKind == JsonValueKind.String) _ = item.GetString();
                else if (item.ValueKind == JsonValueKind.Number && !Finite(item.GetRawText())) return false;
                else if (item.ValueKind == JsonValueKind.Array)
                    foreach (var child in item.EnumerateArray()) pending.Push(child);
                else if (item.ValueKind == JsonValueKind.Object)
                    foreach (var property in item.EnumerateObject())
                    {
                        _ = property.Name;
                        pending.Push(property.Value);
                    }
            }
        }
        catch (InvalidOperationException)
        {
            return false;
        }
        return true;
    }

    // CPython writes no integer of more than this many digits by default, and reads any other number as a double.
    private const int Digits = 4300;

    private static bool Finite(string number) =>
        number.AsSpan().IndexOfAny('.', 'e', 'E') < 0
            ? number.TrimStart('-').Length <= Digits
            : !double.IsInfinity(double.Parse(number, CultureInfo.InvariantCulture));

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
}
