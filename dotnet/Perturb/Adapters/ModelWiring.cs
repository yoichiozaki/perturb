namespace Perturb.Adapters;

/// <summary>Wires a model client's HTTP traffic through a harness arm (ADR 0037).</summary>
public static class ModelWiring
{
    /// <summary>
    /// Wrap the handler that reaches the model, so the model's requests are the <paramref name="operation"/> call and
    /// the HTTP faults of <see cref="FaultHttpHandler"/> apply. Build the model client's <see cref="HttpClient"/> on the
    /// returned handler. While the harness discovers the agent the handler is <paramref name="inner"/> itself.
    /// </summary>
    public static HttpMessageHandler Model<TEnv>(this Wiring<TEnv> wiring, HttpMessageHandler inner,
        string operation = "model") => Model(wiring, inner, operation, retryAfter: true);

    /// <summary>
    /// <see cref="Model{TEnv}(Wiring{TEnv}, HttpMessageHandler, string)"/>, where <paramref name="retryAfter"/> false
    /// sends retried statuses without retry headers (<see cref="FaultHttpHandler.RetryAfter"/>).
    /// </summary>
    public static HttpMessageHandler Model<TEnv>(this Wiring<TEnv> wiring, HttpMessageHandler inner,
        string operation, bool retryAfter)
    {
        ArgumentNullException.ThrowIfNull(wiring);
        ArgumentNullException.ThrowIfNull(inner);
        wiring.Seam(operation, FaultHttpHandler.Faults);
        return wiring.Faulted(operation)
            ? new FaultHttpHandler(wiring.Trial, inner, operation, wiring.Agent, errorNote: "provider_error")
            {
                RetryAfter = retryAfter,
            }
            : inner;
    }
}
