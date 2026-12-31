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
    // How long an answer's batch waits for a call that has not arrived before it starts without it (ADR 0067).
    private static readonly TimeSpan Quiet = TimeSpan.FromMilliseconds(100);

    private readonly Trial trial;
    // The open batches of this port's model answers, by turn, under the arm's lock (ADR 0067).
    private readonly Dictionary<int, Batch> batches = [];

    // The tool calls of one model answer that an adapter runs at once: the indexes that have arrived, and once the
    // batch started, the gather its members run in, by index, or null for a member alone.
    private sealed class Batch(int count)
    {
        public int Count { get; } = count;
        public HashSet<int> Arrived { get; } = [];
        public bool IsStarted { get; set; }
        public TaskCompletionSource Started { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public Group? Group { get; set; }
        public Dictionary<int, int> Positions { get; } = [];
        public int Running { get; set; }
    }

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
    /// Run <paramref name="work"/>, the adapter's call of tool call <paramref name="index"/> of the
    /// <paramref name="count"/> that the model asked for in its answer <paramref name="turn"/>, as a member of one gather
    /// with the other calls of that answer that the framework runs at once (ADR 0067). <paramref name="turn"/> numbers
    /// the answers this port sees, from 0; <paramref name="index"/> is the call's place among the
    /// <paramref name="count"/> calls of the answer that the adapter routes, from 0.
    /// </summary>
    /// <remarks>
    /// The first call to arrive opens the answer's batch. The batch starts when <paramref name="count"/> calls have
    /// arrived, or when no call arrived for 100 ms; a call that never arrives is left out. Then each call that arrived
    /// runs <paramref name="work"/>: two or more run as the members of one gather, in index order, as
    /// <see cref="Trial.GatherAsync{T}(Func{CancellationToken, Task{T}}[])"/> runs its members, and their calls record
    /// <see cref="TraceEvent.Gather"/>; a call alone, a call that arrives after its batch started and a call with
    /// <paramref name="count"/> 1 run <paramref name="work"/> as an ordinary call. Inside a member of a gather,
    /// <paramref name="work"/> runs as it is. A turn, index or count out of range, a count that differs from the one the
    /// batch opened with, and an index that arrives twice are adapter defects. <paramref name="work"/> is a callback
    /// because the membership it runs with cannot flow back out of an awaited method. <paramref name="cancellationToken"/>
    /// is the request's own: cancelled while the call waits for its answer, the call leaves the answer; cancelled while
    /// it runs, its member finishes and the others go on.
    /// </remarks>
    public async Task<T> MemberAsync<T>(int turn, int index, int count, Func<CancellationToken, Task<T>> work,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(work);
        var sync = trial.Sync;
        lock (sync) trial.EnsureActive();
        foreach (var (name, value, top) in new[] { ("turn", turn, int.MaxValue), ("count", count, 256), ("index", index, count - 1) })
        {
            int low = name == "count" ? 1 : 0;
            if (value < low || value > top)
                throw Defect(new ArgumentException($"A tool call's {name} is {low} to {top}, not {value}"));
        }
        using var linked = cancellationToken.CanBeCanceled
            ? CancellationTokenSource.CreateLinkedTokenSource(trial.Cancellation, cancellationToken)
            : null;
        var token = linked?.Token ?? trial.Cancellation;
        if (count == 1 || trial.Membership is not null) return await work(token).ConfigureAwait(false);
        Batch? batch;
        bool alone = false;
        lock (sync)
        {
            if (!batches.TryGetValue(turn, out batch)) batches[turn] = batch = new(count);
            else if (batch.Count != count)
                throw Defect(new ArgumentException($"Turn {turn} has {batch.Count} tool calls, not {count}"));
            // A call that arrives after its batch started runs alone.
            if (batch.IsStarted) alone = true;
            else if (!batch.Arrived.Add(index))
                throw Defect(new ArgumentException($"Tool call {index} of turn {turn} arrived twice"));
            else if (batch.Arrived.Count == count) Start(batch);
        }
        if (alone) return await work(token).ConfigureAwait(false);
        try
        {
            while (true)
            {
                int seen;
                lock (sync)
                {
                    if (batch.IsStarted) break;
                    seen = batch.Arrived.Count;
                }
                await Task.WhenAny(batch.Started.Task, Task.Delay(Quiet, token)).ConfigureAwait(false);
                token.ThrowIfCancellationRequested();
                lock (sync)
                    if (!batch.IsStarted && batch.Arrived.Count == seen) Start(batch);
            }
        }
        catch (Exception)
        {
            lock (sync)
            {
                if (batch.IsStarted) Finish(turn, batch, index);
                else
                {
                    batch.Arrived.Remove(index);
                    if (batch.Arrived.Count == 0 && batches.GetValueOrDefault(turn) == batch) batches.Remove(turn);
                }
            }
            throw;
        }
        try
        {
            if (batch.Group is { } group) trial.Membership = new(group, batch.Positions[index]);
            return await work(token).ConfigureAwait(false);
        }
        finally
        {
            lock (sync) Finish(turn, batch, index);
        }
    }

    /// <inheritdoc cref="MemberAsync{T}(int, int, int, Func{CancellationToken, Task{T}}, CancellationToken)"/>
    public Task MemberAsync(int turn, int index, int count, Func<CancellationToken, Task> work,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(work);
        return MemberAsync(turn, index, count, async ct =>
        {
            await work(ct).ConfigureAwait(false);
            return true;
        }, cancellationToken);
    }

    private void Start(Batch batch)
    {
        batch.IsStarted = true;
        var order = batch.Arrived.Order().ToArray();
        batch.Running = order.Length;
        if (order.Length > 1)
        {
            batch.Group = trial.Join(order.Length);
            for (int n = 0; n < order.Length; n++) batch.Positions[order[n]] = n;
        }
        batch.Started.TrySetResult();
    }

    private void Finish(int turn, Batch batch, int index)
    {
        if (batch.Group is { } group) group.Finish(batch.Positions[index]);
        if (--batch.Running == 0)
        {
            if (batch.Group is { } done) trial.Leave(done);
            if (batches.GetValueOrDefault(turn) == batch) batches.Remove(turn);
        }
    }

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

    /// <summary>
    /// <see cref="Expose"/> for a report that can come after the arm ended, such as whether the client read a response
    /// body: once the arm has ended, reached its deadline or is stopping, the report is dropped, the effect stays
    /// <c>unknown</c> and the result is <c>false</c>. Otherwise it reports as <see cref="Expose"/> does and returns
    /// <c>true</c>.
    /// </summary>
    public bool TryExpose(int attempt, int rule, bool applied) => trial.TryExpose(attempt, rule, applied);

    /// <summary><see cref="Trial.Note"/>: a diagnostic observation that no rule or check reads.</summary>
    public void Note(string name, string agent = "agent") => trial.Note(name, agent);

    /// <summary>
    /// Whether <paramref name="error"/> is the arm's stop or a cancellation of the request itself rather than an outcome
    /// of the exchange. An adapter leaves the effects of an interrupted request unknown.
    /// </summary>
    public static bool Interrupted(Exception error, CancellationToken cancellationToken) =>
        Trial.Interrupted(error, cancellationToken);
}
