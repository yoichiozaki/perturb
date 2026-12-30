namespace Perturb;

/// <summary>
/// The trial as an adapter drives it. A scenario calls <see cref="Trial.ReadAsync{T}(string, Func{CancellationToken,
/// Task{T}}, Func{string, T}, string)"/>, <c>CallAsync</c> and <c>WriteAsync</c>; an adapter that turns a framework's
/// traffic into operations uses a port instead, which adds what only an adapter knows: the custom kinds it can apply
/// at that call (<c>offers</c>, for exploration to try there), the request's own cancellation, <see cref="Defect"/>,
/// which ends the arm as Infrastructure Error even if a framework swallows the exception, and <see cref="Expose"/>, its
/// report of what a continued effect did. The shipped adapters use nothing else from the core.
/// </summary>
public sealed class Port
{
    private readonly Trial trial;

    public Port(Trial trial)
    {
        ArgumentNullException.ThrowIfNull(trial);
        this.trial = trial;
    }

    /// <summary>The registered operations and their kinds.</summary>
    public IReadOnlyDictionary<string, OperationKind> Operations => trial.Operations;

    /// <summary>
    /// <see cref="Trial.CallAsync{T}(string, Func{CancellationToken, Task{T}}, string)"/>, offering
    /// <paramref name="offers"/> at this call. A kind no handler is registered for is dropped, as the adapter cannot
    /// apply it in this experiment. <paramref name="cancellationToken"/> is the request's own; the operation observes it
    /// with the arm's.
    /// </summary>
    public Task<T> CallAsync<T>(string operation, Func<CancellationToken, Task<T>> call, string agent = "agent",
        IReadOnlySet<string>? offers = null, CancellationToken cancellationToken = default) =>
        trial.CallAsync(operation, call, agent, offers, cancellationToken);

    /// <summary>
    /// <see cref="Trial.ReadAsync{T}(string, Func{CancellationToken, Task{T}}, Func{string, T}, string)"/>, offering
    /// <paramref name="offers"/> at this call.
    /// </summary>
    public Task<T> ReadAsync<T>(string operation, Func<CancellationToken, Task<T>> read, Func<string, T> replacement,
        string agent = "agent", IReadOnlySet<string>? offers = null, CancellationToken cancellationToken = default) =>
        trial.ReadAsync(operation, read, replacement, agent, offers, cancellationToken);

    /// <summary>
    /// <see cref="Trial.WriteAsync{T}(string, Func{CancellationToken, Task{Receipt{T}}}, string)"/>, offering
    /// <paramref name="offers"/> at this call.
    /// </summary>
    public Task<T> WriteAsync<T>(string operation, Func<CancellationToken, Task<Receipt<T>>> write,
        string agent = "agent", IReadOnlySet<string>? offers = null, CancellationToken cancellationToken = default) =>
        trial.WriteAsync(operation, write, agent, offers, cancellationToken);

    /// <summary>
    /// Latch an adapter or host defect and return <paramref name="error"/> to throw: the arm ends as Infrastructure
    /// Error even if a framework swallows it. A summary names its type and not its message, which can hold a payload.
    /// </summary>
    public Exception Defect(Exception error)
    {
        ArgumentNullException.ThrowIfNull(error);
        return trial.Fail(error, authored: false);
    }

    /// <summary><see cref="Trial.Expose"/>: what a continued effect did.</summary>
    public void Expose(int attempt, int rule, bool applied) => trial.Expose(attempt, rule, applied);

    /// <summary><see cref="Trial.Note"/>: a diagnostic observation that no rule or check reads.</summary>
    public void Note(string name, string agent = "agent") => trial.Note(name, agent);

    /// <summary>
    /// Whether <paramref name="error"/> is the arm's stop or a cancellation of the request itself rather than an outcome
    /// of the exchange. An adapter leaves the effects of an interrupted request unknown.
    /// </summary>
    public static bool Interrupted(Exception error, CancellationToken cancellationToken) =>
        Trial.Interrupted(error, cancellationToken);
}
