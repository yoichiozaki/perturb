using System.Net;
using System.Net.Http.Headers;
using System.Text;

namespace Perturb.Adapters;

/// <summary>
/// Model-call faults at the HTTP layer for any <see cref="HttpClient"/>-based SDK. Faults surface as real HTTP
/// responses or a timeout, so the client SDK's own exception types and retry policy run. Every attempt, including
/// SDK retries, is one invocation of the operation. Register <c>operation</c> as <see cref="OperationKind.Call"/>.
/// </summary>
/// <remarks>
/// <c>timeout</c> throws <see cref="TaskCanceledException"/> with an inner <see cref="TimeoutException"/>, the
/// shape <see cref="HttpClient"/> uses for its own timeout. <c>fail</c> and <c>server_error</c> return 500,
/// <c>rate_limit</c> 429 and <c>overloaded</c> 503, each with <c>retry-after: 0</c>. <c>delay</c> waits and then
/// sends the real request. With <c>errorNote</c>, a real response with status 400 or above, or a real exception
/// other than a cancellation, records that note; injected faults never do. A cancellation, including the
/// <see cref="HttpClient"/> timeout, is not noted, because the handler cannot tell it from the caller's own.
/// Notes do not affect rules or checks.
/// </remarks>
public sealed class FaultHttpHandler : DelegatingHandler
{
    private static readonly Dictionary<string, HttpStatusCode> Status = new()
    {
        ["fail"] = HttpStatusCode.InternalServerError,
        ["server_error"] = HttpStatusCode.InternalServerError,
        ["rate_limit"] = HttpStatusCode.TooManyRequests,
        ["overloaded"] = HttpStatusCode.ServiceUnavailable,
    };

    private readonly Trial trial;
    private readonly string operation;
    private readonly string agent;
    private readonly string? errorNote;

    // The operation whose HTTP request is in flight in this async flow.
    private static readonly AsyncLocal<string?> Sending = new();

    /// <summary>Pass to the <see cref="Runner"/> to enable the custom HTTP fault kinds.</summary>
    public static IReadOnlyDictionary<string, FaultHandler> Faults { get; } = new Dictionary<string, FaultHandler>
    {
        ["rate_limit"] = Signal,
        ["server_error"] = Signal,
        ["overloaded"] = Signal,
    };

    public FaultHttpHandler(Trial trial, HttpMessageHandler inner, string operation = "model", string agent = "agent",
        string? errorNote = null)
        : base(inner)
    {
        ArgumentNullException.ThrowIfNull(trial);
        if (!trial.Operations.TryGetValue(operation, out var kind) || kind != OperationKind.Call)
            throw new ArgumentException($"Register {operation} as a call operation.", nameof(operation));
        this.trial = trial;
        this.operation = operation;
        this.agent = Experiment.ValidateLabel(agent);
        this.errorNote = errorNote is null ? null : Experiment.ValidateLabel(errorNote);
    }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        Sending.Value = operation;
        try
        {
            return await trial.CallAsync(operation, async token =>
            {
                using var linked = CancellationTokenSource.CreateLinkedTokenSource(token, cancellationToken);
                HttpResponseMessage response;
                try
                {
                    response = await base.SendAsync(request, linked.Token).ConfigureAwait(false);
                }
                catch (Exception ex) when (errorNote is not null && ex is not OperationCanceledException)
                {
                    trial.Note(errorNote, agent);
                    throw;
                }
                if (errorNote is not null && (int)response.StatusCode >= 400) trial.Note(errorNote, agent);
                return response;
            }, agent).ConfigureAwait(false);
        }
        catch (InjectedFault fault) when (fault.Kind == "timeout")
        {
            throw new TaskCanceledException("Perturb injected a request timeout.",
                new TimeoutException("Perturb injected a request timeout."));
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
            response.Headers.RetryAfter = new RetryConditionHeaderValue(TimeSpan.Zero);
            response.Headers.TryAddWithoutValidation("retry-after-ms", "0");
            return response;
        }
        finally
        {
            Sending.Value = null;
        }
    }

    private static ValueTask<FaultEffect> Signal(FaultContext context, CancellationToken cancellationToken) =>
        Sending.Value == context.Fault.Operation ? ValueTask.FromResult(FaultEffect.Fail)
            : throw new InvalidOperationException($"Fault kind '{context.Fault.Kind}' produces an HTTP status, so " +
                $"'{context.Fault.Operation}' must be the operation of a FaultHttpHandler.");
}
