using System.Collections.Frozen;
using System.IO.Compression;
using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;

namespace Perturb.Adapters;

/// <summary>
/// Model-call faults at the HTTP layer for any <see cref="HttpClient"/>-based SDK. Faults surface as real HTTP
/// responses or a timeout, so the client SDK's own exception types and retry policy run. Every attempt, including
/// SDK retries, is one invocation of the operation. Register <c>operation</c> as <see cref="OperationKind.Call"/>.
/// </summary>
/// <remarks>
/// <c>timeout</c> throws <see cref="TaskCanceledException"/> with an inner <see cref="TimeoutException"/>, the
/// shape <see cref="HttpClient"/> uses for its own timeout. <c>fail</c> and <c>server_error</c> return 500,
/// <c>rate_limit</c> 429 and <c>overloaded</c> 503, each with <c>retry-after: 0</c> and <c>retry-after-ms: 1</c>, which
/// the OpenAI SDKs honor, so their back-off does not slow an offline search; with <see cref="RetryAfter"/> false they
/// carry no retry header, and each SDK waits its own back-off. <c>unauthorized</c> returns 401 and <c>forbidden</c>
/// 403, which the SDKs do not retry, without retry headers. <c>delay</c> waits and then
/// sends the real request. <c>cut</c> sends the real request and returns the real status and headers, but the body
/// stops after the first half of its bytes with <see cref="HttpIOException"/>
/// (<see cref="HttpRequestError.ResponseEnded"/>), as when a proxy drops the connection: a stream yields its first
/// events and then fails, and a client that reads the whole body fails as on a lost connection. <c>truncate</c>
/// returns the real response to a Chat Completions or Responses request as if it had hit the output limit: the first
/// half of its text, by code points, no tool calls, and the length stop (<c>finish_reason</c> <c>length</c>;
/// <c>status</c> <c>incomplete</c> for <c>max_output_tokens</c>), streamed or not. <c>malformed_arguments</c> returns the same real response with the arguments of every tool call cut to
/// their first half, so they no longer parse; text, stop reason and a response without tool calls are unchanged.
/// <c>content_filter</c> returns it as Azure OpenAI returns a completion its content filter withheld: no text, no tool
/// calls, and the filter stop (<c>finish_reason</c> <c>content_filter</c>; <c>status</c> <c>incomplete</c> for
/// <c>content_filter</c>), streamed or not. <c>unknown_tool</c> renames the first function call of each answer to
/// <c>perturb_unknown_tool</c>. <c>wrong_type_arguments</c> replaces the first scalar of each function call's arguments
/// that parse to an object by another JSON type: a string by its length, any other value by a string of its text.
/// <c>repeated_call</c> adds a copy of each answer's first function call, with <c>_perturb</c> after its ids; the
/// service stored the answer without it, so a later Responses request through the handler that answers a copy without
/// stating it, as a client that continues a stored response sends it, gets the copy stated (ADR 0071).
/// <c>refusal</c> returns the API's refusal instead of the text. <c>stream_error</c> keeps the first half of a stream's
/// events and ends it with the API's error event, still with status 200; a JSON answer passes unchanged. For all of
/// them, a real error response passes unchanged; on any other request, or a body that is not the API's result, the arm
/// ends as Infrastructure Error, and the fault is applied when it changed what the client parses.
/// <c>prompt_filter</c> does not send the request and answers a Chat Completions or Responses request as Azure OpenAI
/// answers a filtered prompt: 400, with error code <c>content_filter</c> and the inner error
/// <c>ResponsibleAIPolicyViolation</c>; on any other request the arm ends as Infrastructure Error. With
/// <c>errorNote</c>, a real response with status 400 or above, or a real exception other than a cancellation,
/// records that note; injected faults never do. A cancellation, including the <see cref="HttpClient"/> timeout, is
/// not noted, because the handler cannot tell it from the caller's own. Notes do not affect rules or checks.
/// </remarks>
public sealed class FaultHttpHandler : DelegatingHandler
{
    private static readonly Dictionary<string, HttpStatusCode> Status = new()
    {
        ["fail"] = HttpStatusCode.InternalServerError,
        ["server_error"] = HttpStatusCode.InternalServerError,
        ["rate_limit"] = HttpStatusCode.TooManyRequests,
        ["overloaded"] = HttpStatusCode.ServiceUnavailable,
        ["unauthorized"] = HttpStatusCode.Unauthorized,
        ["forbidden"] = HttpStatusCode.Forbidden,
    };

    // The statuses that the SDKs do not retry, which carry no retry headers.
    private static readonly FrozenSet<string> Final = FrozenSet.Create(StringComparer.Ordinal, "unauthorized", "forbidden");

    private readonly Port port;
    private readonly string operation;
    private readonly string agent;
    private readonly string? errorNote;

    // The function calls repeated_call added to Responses answers, which the service never stored (ADR 0071).
    private readonly List<ModelResponses.StatedCall> copies = [];

    // The request in flight in this async flow: its operation, the model API it calls, if any, and the fault that
    // rewrites its response (cut or a rewriting kind). A fault handler marks that fault on this object.
    private sealed class Flight(string operation, string? api, ProposalSwap? proposal)
    {
        public string Operation { get; } = operation;

        public string? Api { get; } = api;

        public ProposalSwap? Proposal { get; } = proposal;

        public string? Effect { get; set; }

        // The attempt and rule of every effect a handler continued; only the last of them acts.
        public List<(int Attempt, int Rule)> Injections { get; } = [];
    }

    private static readonly AsyncLocal<Flight?> Sending = new();

    // Exploration tries these kinds at every request of a handler: the rewrites and the statuses that the SDKs do not
    // retry only where the request calls a model API. The retried status kinds are left to the fail signal, which
    // returns 500 at the same place.
    private static readonly FrozenSet<string> Offers = FrozenSet.Create(StringComparer.Ordinal, "cut");

    private static readonly FrozenSet<string> ModelOffers =
        FrozenSet.Create(StringComparer.Ordinal, ["cut", PromptFilter, .. ModelResponses.Kinds, .. Final]);

    private const string PromptFilter = "prompt_filter";
    private const string Swap = "swap_subject";

    // The kinds that continue act on the response; the others fail before sending.
    private static readonly FaultHandler Response = FaultPhases.Phased(FaultPhase.Response, Signal);

    /// <summary>Opt in to proposal.v1. Not included in Faults or exploration.</summary>
    public static IReadOnlyDictionary<string, FaultHandler> ProposalFaults { get; } =
        new Dictionary<string, FaultHandler> { [Swap] = Response }.ToFrozenDictionary();

    /// <summary>The arm-local fixture for the proposal.v1 profile, on a JSON or streamed answer.</summary>
    public ProposalSwap? Proposal { get; init; }

    // What Azure OpenAI answers a filtered prompt; conformance/prompt-filter.json pins it for both languages.
    private const string PromptFiltered = """{"error":{"message":"Perturb injected prompt_filter: the response was filtered due to the prompt triggering Azure OpenAI's content management policy.","type":null,"param":"prompt","code":"content_filter","status":400,"innererror":{"code":"ResponsibleAIPolicyViolation"}}}""";

    /// <summary>Pass to the <see cref="Runner"/> to enable the custom HTTP fault kinds.</summary>
    public static IReadOnlyDictionary<string, FaultHandler> Faults { get; } = new Dictionary<string, FaultHandler>
    {
        ["rate_limit"] = Signal,
        ["server_error"] = Signal,
        ["overloaded"] = Signal,
        ["unauthorized"] = Signal,
        ["forbidden"] = Signal,
        ["cut"] = Response,
        ["truncate"] = Response,
        ["malformed_arguments"] = Response,
        ["content_filter"] = Response,
        ["unknown_tool"] = Response,
        ["wrong_type_arguments"] = Response,
        ["repeated_call"] = Response,
        ["refusal"] = Response,
        ["stream_error"] = Response,
        [PromptFilter] = Signal,
    };

    /// <summary>
    /// Whether <c>fail</c>, <c>server_error</c>, <c>rate_limit</c> and <c>overloaded</c> carry <c>retry-after: 0</c>
    /// and <c>retry-after-ms: 1</c>; when false they carry no retry header, and the SDK waits its own back-off.
    /// </summary>
    public bool RetryAfter { get; init; } = true;

    public FaultHttpHandler(Trial trial, HttpMessageHandler inner, string operation = "model", string agent = "agent",
        string? errorNote = null)
        : base(inner)
    {
        ArgumentNullException.ThrowIfNull(trial);
        if (!trial.Operations.TryGetValue(operation, out var kind) || kind != OperationKind.Call)
            throw new ArgumentException($"Register {operation} as a call operation.", nameof(operation));
        port = new Port(trial);
        this.operation = operation;
        this.agent = Experiment.ValidateLabel(agent);
        this.errorNote = errorNote is null ? null : Experiment.ValidateLabel(errorNote);
    }

    protected override HttpResponseMessage Send(HttpRequestMessage request, CancellationToken cancellationToken) =>
        throw port.Defect(new InvalidOperationException(
            "FaultHttpHandler supports asynchronous requests only; use SendAsync."));

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        var flight = new Flight(operation, ModelResponses.Api(request.RequestUri), Proposal);
        if (Proposal is not null)
        {
            try
            {
                if (operation != "model" || flight.Api is null || request.Content is null)
                    throw new FormatException();
                var payload = await request.Content.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
                var fixture = ModelResponses.Fixture(ModelResponses.StrictUtf8.GetString(payload));
                if (fixture.TryGetPropertyValue("stream", out var stream) &&
                    stream?.GetValueKind() is not (JsonValueKind.True or JsonValueKind.False))
                    throw new FormatException();
            }
            catch (Exception error) when (error is not OperationCanceledException and not ExperimentStoppedException)
            {
                throw port.Defect(new InvalidOperationException("Expected a model request."));
            }
        }
        if (flight.Api == ModelResponses.Responses) await RestateAsync(request, cancellationToken).ConfigureAwait(false);
        Sending.Value = flight;
        try
        {
            HttpResponseMessage response;
            try
            {
                response = await port.CallAsync(operation, async token =>
            {
                HttpResponseMessage response;
                try
                {
                    response = await base.SendAsync(request, token).ConfigureAwait(false);
                }
                catch (Exception ex) when (errorNote is not null && ex is not OperationCanceledException)
                {
                    port.Note(errorNote, agent);
                    throw;
                }
                if (errorNote is not null && (int)response.StatusCode >= 400) port.Note(errorNote, agent);
                return response;
            }, agent, Proposal is not null ? FrozenSet<string>.Empty : flight.Api is null ? Offers : ModelOffers,
                cancellationToken).ConfigureAwait(false);
            }
            catch (Exception error) when (flight.Injections.Count != 0 && !Port.Interrupted(error, cancellationToken))
            {
                // A later rule or the real exchange ended the call first. A stop or a cancellation leaves the effect
                // unknown, as in Python, where neither is an Exception.
                Expose(flight, false);
                throw;
            }
            if (flight.Effect == "cut") return await CutAsync(response, flight, cancellationToken).ConfigureAwait(false);
            if (flight.Effect is { } kind && (kind == Swap || ModelResponses.Kinds.Contains(kind)))
            {
                var (rewritten, changed) = await RewriteAsync(response, flight, cancellationToken).ConfigureAwait(false);
                Expose(flight, changed);
                return rewritten;
            }
            return response;
        }
        catch (InjectedFault fault) when (fault.Kind == "timeout")
        {
            throw new TaskCanceledException("Perturb injected a request timeout.",
                new TimeoutException("Perturb injected a request timeout."));
        }
        catch (InjectedFault fault) when (fault.Kind == PromptFilter)
        {
            return new HttpResponseMessage(HttpStatusCode.BadRequest)
            {
                RequestMessage = request,
                Content = new StringContent(PromptFiltered, Encoding.UTF8, "application/json"),
            };
        }
        catch (InjectedFault fault)
        {
            var status = Status.GetValueOrDefault(fault.Kind, HttpStatusCode.InternalServerError);
            // Fault kinds are validated labels, so they need no JSON escaping.
            var body = "{\"error\":{\"message\":\"Perturb injected " + fault.Kind + "\",\"type\":\"" + fault.Kind +
                "\",\"code\":\"" + (int)status + "\"}}";
            var response = new HttpResponseMessage(status)
            {
                RequestMessage = request,
                Content = new StringContent(body, Encoding.UTF8, "application/json"),
            };
            if (RetryAfter && !Final.Contains(fault.Kind))
            {
                response.Headers.RetryAfter = new RetryConditionHeaderValue(TimeSpan.Zero);
                response.Headers.TryAddWithoutValidation("retry-after-ms", "1");
            }
            return response;
        }
        finally
        {
            Sending.Value = null;
        }
    }

    // Report each continued effect: only the last one acts, and it is applied when it changed the response.
    private void Expose(Flight flight, bool changed)
    {
        for (int n = 0; n < flight.Injections.Count; n++)
            port.Expose(flight.Injections[n].Attempt, flight.Injections[n].Rule, changed && n == flight.Injections.Count - 1);
        flight.Injections.Clear();
    }


    private static ValueTask<FaultEffect> Signal(FaultContext context, CancellationToken cancellationToken)
    {
        var flight = Sending.Value;
        if (flight is null || flight.Operation != context.Fault.Operation)
            throw new InvalidOperationException($"Fault kind '{context.Fault.Kind}' acts on an HTTP response, so " +
                $"'{context.Fault.Operation}' must be the operation of a FaultHttpHandler.");
        var kind = context.Fault.Kind;
        if (kind == Swap)
        {
            if (flight.Proposal is null || flight.Api is null || flight.Effect is not null ||
                flight.Operation != "model" || context.Call != 1 || context.Rule != 1 || context.Fault.Invocation != 1)
                throw new InvalidOperationException("Expected the registered proposal.v1 model call.");
            flight.Proposal.Record("selected");
            flight.Effect = kind;
            flight.Injections.Add((context.Attempt, context.Rule));
            return ValueTask.FromResult(FaultEffect.Continue);
        }
        if (flight.Proposal is not null)
            throw new InvalidOperationException("Cannot combine proposal.v1 with another HTTP fault.");
        if ((ModelResponses.Kinds.Contains(kind) || kind == PromptFilter) && flight.Api is null)
            throw new InvalidOperationException($"Fault kind '{kind}' answers a Chat Completions or Responses " +
                "request, and this request calls neither.");
        if (kind != "cut" && !ModelResponses.Kinds.Contains(kind)) return ValueTask.FromResult(FaultEffect.Fail);
        flight.Effect = context.Fault.Kind;
        flight.Injections.Add((context.Attempt, context.Rule));
        return ValueTask.FromResult(FaultEffect.Continue);
    }

    // The real response, rewritten by the flight's fault, and whether the rewrite changed what the client parses. A real
    // error passes unchanged.
    private async Task<(HttpResponseMessage Response, bool Changed)> RewriteAsync(HttpResponseMessage response,
        Flight flight, CancellationToken cancellationToken)
    {
        if (!response.IsSuccessStatusCode || flight.Api is null)
        {
            try { flight.Proposal?.Record("non-success"); }
            catch
            {
                response.Dispose();
                throw;
            }
            return (response, false);
        }
        var real = response.Content;
        byte[] body;
        try
        {
            body = Decompress(await real.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false),
                real.Headers.ContentEncoding);
        }
        catch (Exception ex)
        {
            response.Dispose();
            if (errorNote is not null && ex is not OperationCanceledException) port.Note(errorNote, agent);
            throw;
        }
        byte[] rewritten;
        bool changed;
        try
        {
            rewritten = ModelResponses.Rewrite(flight.Effect!, flight.Api, real.Headers.ContentType?.MediaType, body,
                flight.Proposal);
            changed = !rewritten.AsSpan().SequenceEqual(ModelResponses.Canonical(real.Headers.ContentType?.MediaType, body));
        }
        catch (Exception error) when (flight.Proposal is not null)
        {
            response.Dispose();
            if (error is OperationCanceledException or ExperimentStoppedException) throw;
            throw port.Defect(new InvalidOperationException("Invalid proposal fixture."));
        }
        // A body that is not the API's result ends the arm, whatever reading it throws, as in Python and TypeScript;
        // the client never sees the exception (#55).
        catch (Exception e) when (!Port.Interrupted(e, cancellationToken))
        {
            response.Dispose();
            throw port.Defect(new InvalidOperationException(
                $"Fault kind '{flight.Effect}' cannot rewrite this response: {e.Message}", e));
        }
        if (changed && flight.Effect == "repeated_call" && flight.Api == ModelResponses.Responses)
        {
            var found = ModelResponses.Copies(real.Headers.ContentType?.MediaType, rewritten);
            lock (copies)
                foreach (var copy in found)
                    if (!copies.Contains(copy)) copies.Add(copy);
        }
        // The body is decoded and has a new length, so no encoding or framing of the old body stays.
        var content = new ByteArrayContent(rewritten);
        foreach (var header in real.Headers)
            if (header.Key is not ("Content-Length" or "Content-Encoding"))
                content.Headers.TryAddWithoutValidation(header.Key, header.Value);
        response.Content = content;
        response.Headers.TransferEncoding.Clear();
        response.Headers.TransferEncodingChunked = null;
        real.Dispose();
        return (response, changed);
    }

    // A Responses request whose input answers a call repeated_call added without stating it, as a client that continues
    // a stored response sends it, with that call stated before its first answer; any other passes unchanged (ADR 0071).
    private async Task RestateAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        ModelResponses.StatedCall[] added;
        lock (copies) added = [.. copies];
        if (added.Length == 0 || request.Content is not { } real) return;
        var body = await real.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
        if (ModelResponses.Restated(body, added) is not { } restated) return;
        var content = new ByteArrayContent(restated);
        foreach (var header in real.Headers)
            if (header.Key != "Content-Length") content.Headers.TryAddWithoutValidation(header.Key, header.Value);
        request.Content = content;
    }

    // The body as httpx reads it, and fetch where it knows every coding: each coding it knows undone, the last first,
    // and one it does not know left as it is. A body that does not decode is the provider's failure, as one that does
    // not arrive is, so the client sees it and the effect stays unknown (#55).
    private static byte[] Decompress(byte[] body, ICollection<string> encodings)
    {
        if (encodings.Count == 0) return body;
        byte[] current = body;
        foreach (var encoding in encodings.Reverse())
        {
            Func<byte[], byte[]>? decode = encoding.Trim().ToLowerInvariant() switch
            {
                "gzip" or "x-gzip" => coded => Decode(coded, input => new GZipStream(input, CompressionMode.Decompress)),
                // RFC 9110 section 8.4.1.2: deflate is the zlib format; some servers send raw deflate, which httpx
                // also reads when the zlib format fails.
                "deflate" => Inflate,
                "br" => coded => Decode(coded, input => new BrotliStream(input, CompressionMode.Decompress)),
                _ => null,
            };
            if (decode is null) continue;
            try
            {
                current = decode(current);
            }
            // BrotliStream throws InvalidOperationException on data that is not Brotli.
            catch (Exception e) when (e is InvalidDataException or InvalidOperationException)
            {
                throw new HttpRequestException(HttpRequestError.InvalidResponse,
                    $"Perturb could not decode the response body as '{encoding.Trim()}'.", e);
            }
        }
        return current;
    }

    private static byte[] Inflate(byte[] body)
    {
        try
        {
            return Decode(body, input => new ZLibStream(input, CompressionMode.Decompress));
        }
        catch (InvalidDataException)
        {
            return Decode(body, input => new DeflateStream(input, CompressionMode.Decompress));
        }
    }

    private static byte[] Decode(byte[] body, Func<Stream, Stream> decoder)
    {
        using var input = new MemoryStream(body);
        using var stream = decoder(input);
        using var output = new MemoryStream();
        stream.CopyTo(output);
        return output.ToArray();
    }

    // The real response, whose body stops halfway with a dropped connection. The cut is applied when the client reads
    // up to it and ineffective when the client disposes the body first; the effects before it on the request are
    // ineffective at once (ADR 0072).
    private async Task<HttpResponseMessage> CutAsync(HttpResponseMessage response, Flight flight,
        CancellationToken cancellationToken)
    {
        var real = response.Content;
        byte[] body;
        try
        {
            body = await real.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
        }
        catch (Exception ex)
        {
            response.Dispose();
            if (errorNote is not null && ex is not OperationCanceledException) port.Note(errorNote, agent);
            throw;
        }
        var (attempt, rule) = flight.Injections[^1];
        for (int n = 0; n < flight.Injections.Count - 1; n++)
            port.Expose(flight.Injections[n].Attempt, flight.Injections[n].Rule, false);
        flight.Injections.Clear();
        int reported = 0;
        void Report(bool applied)
        {
            if (Interlocked.Exchange(ref reported, 1) == 0) port.TryExpose(attempt, rule, applied);
        }
        var content = new StreamContent(new CutStream(body.AsMemory(0, body.Length / 2), Report));
        foreach (var header in real.Headers) content.Headers.TryAddWithoutValidation(header.Key, header.Value);
        response.Content = content;
        real.Dispose();
        return response;
    }

    private sealed class CutStream(ReadOnlyMemory<byte> kept, Action<bool> report) : Stream
    {
        private int position;

        public override bool CanRead => true;

        public override bool CanSeek => false;

        public override bool CanWrite => false;

        public override long Length => throw new NotSupportedException();

        public override long Position
        {
            get => throw new NotSupportedException();
            set => throw new NotSupportedException();
        }

        public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));

        public override int Read(Span<byte> buffer)
        {
            if (buffer.IsEmpty) return 0;
            if (position == kept.Length)
            {
                report(true);
                throw new HttpIOException(HttpRequestError.ResponseEnded,
                    "Perturb cut the response body: the connection closed early.");
            }
            var count = Math.Min(buffer.Length, kept.Length - position);
            kept.Span.Slice(position, count).CopyTo(buffer);
            position += count;
            return count;
        }

        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            cancellationToken.ThrowIfCancellationRequested();
            return ValueTask.FromResult(Read(buffer.Span));
        }

        public override Task<int> ReadAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken) =>
            ReadAsync(buffer.AsMemory(offset, count), cancellationToken).AsTask();

        public override void Flush() { }

        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();

        public override void SetLength(long value) => throw new NotSupportedException();

        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();

        protected override void Dispose(bool disposing)
        {
            if (disposing) report(false);
            base.Dispose(disposing);
        }
    }
}
