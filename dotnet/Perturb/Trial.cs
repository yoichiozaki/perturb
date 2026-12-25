using System.Diagnostics.CodeAnalysis;

namespace Perturb;

public sealed record TraceEvent(int Seq, string Kind, string Name, string Agent, int Rule);
/// <summary>
/// What a custom fault handler knows: the fault, the trial number, the 1-based rule index in the definition, the
/// arm's global call number (counting every operation) and the agent. The handler runs inside the operation call.
/// </summary>
public sealed record FaultContext(Fault Fault, int Trial, int Rule, int Call, string Agent);
public enum FaultEffect { Continue, Fail }
public delegate ValueTask<FaultEffect> FaultHandler(FaultContext context, CancellationToken cancellationToken);

public sealed class InjectedFault : Exception
{
    internal InjectedFault(string kind) : base("Injected fault.") => Kind = kind;
    public string Kind { get; }
}

/// <summary>
/// Stops the arm. Do not convert it into an ordinary tool error: adapters translate it into the framework's
/// terminate signal. A host that swallows it cannot hide the stop; the arm still ends Aborted.
/// </summary>
public sealed class ExperimentStoppedException : Exception
{
    internal ExperimentStoppedException() : base("The experiment arm was stopped.") { }
}

internal sealed class Schedule(Experiment experiment, int trial, bool enabled)
{
    private readonly int[] invocations = new int[experiment.Faults.Count];
    internal int[] Applications { get; } = new int[experiment.Faults.Count];
    internal HashSet<string> Marks { get; } = [];
    internal int Calls { get; private set; }

    internal List<int> Enter(string operation, string agent)
    {
        Calls++;
        List<int> eligible = [];
        if (!enabled) return eligible;
        // Snapshot every invocation before applying even the first terminal rule.
        for (int i = 0; i < experiment.Faults.Count; ++i)
        {
            var fault = experiment.Faults[i];
            if (fault.Operation != operation || (fault.Agent != null && agent != fault.Agent)
                || (fault.After != null && !Marks.Contains(fault.After))) continue;
            int invocation = ++invocations[i];
            if ((fault.Invocation == null || invocation == fault.Invocation) && Calls >= fault.Start && Calls <= fault.End
                && Applications[i] < fault.Limit
                && (experiment.Seed + trial * 1009 + (i + 1) * 9176 + Calls * 7919) % 10000 < fault.Chance)
                eligible.Add(i);
        }
        return eligible;
    }
}

public sealed class Trial
{
    private readonly Experiment experiment;
    private readonly ScenarioRegistry.Target target;
    private readonly IReadOnlyDictionary<string, FaultHandler> handlers;
    private readonly Func<bool>? stop;
    private readonly CancellationToken token;
    private readonly CancellationTokenSource source;
    private readonly CancellationToken cancellation;
    private readonly Schedule schedule;
    private readonly List<TraceEvent> events = [];
    private readonly List<Task> children = [];
    private readonly SemaphoreSlim gate = new(1, 1);
    private readonly AsyncLocal<bool> executing = new();
    private bool stopped;
    private bool completed;
    private Exception? failure;
    private TraceEvent[]? final;

    public int Number { get; }
    public string Arm { get; }

    /// <summary>Registered boundaries, for adapters that route framework calls.</summary>
    public IReadOnlyDictionary<string, OperationKind> Operations => target.Operations;

    internal Trial(Experiment experiment, ScenarioRegistry.Target target, int number, string arm,
        IReadOnlyDictionary<string, FaultHandler> handlers, Func<bool>? stop, CancellationToken token,
        CancellationTokenSource cancellation)
    {
        this.experiment = experiment;
        this.target = target;
        this.handlers = handlers;
        this.stop = stop;
        this.token = token;
        source = cancellation;
        this.cancellation = cancellation.Token;
        Number = number;
        Arm = arm;
        schedule = new(experiment, number, arm == "treatment");
    }

    /// <summary>Linked to the host token; also cancelled when the arm deadline elapses.</summary>
    internal CancellationToken Cancellation => cancellation;

    public void Mark(string name, string agent = "agent")
    {
        lock (events)
        {
            EnsureActive();
            Experiment.ValidateLabel(name);
            Experiment.ValidateLabel(agent);
            schedule.Marks.Add(name);
            Record("mark", name, agent);
        }
    }

    /// <summary>
    /// Record a diagnostic, such as a real provider error. Rules and checks ignore notes, and <c>within</c> windows do
    /// not count them, so observing never changes a verdict.
    /// </summary>
    public void Note(string name, string agent = "agent")
    {
        lock (events)
        {
            EnsureActive();
            Experiment.ValidateLabel(name);
            Experiment.ValidateLabel(agent);
            Record("note", name, agent);
        }
    }

    public Task Fork(Func<CancellationToken, Task> work)
    {
        lock (events)
        {
            EnsureActive();
            if (children.Count >= 256) Stop();
            var child = Task.Run(() => work(cancellation), cancellation);
            children.Add(child);
            return child;
        }
    }

    /// <summary>Abort the arm: cancel its token, which managed children receive, and throw.</summary>
    [DoesNotReturn]
    public void Stop()
    {
        lock (events) stopped = true;
        try { _ = source.CancelAsync(); }
        catch (ObjectDisposedException) { }
        throw new ExperimentStoppedException();
    }

    /// <summary>The first host or adapter defect in this arm; the arm ends as Infrastructure Error.</summary>
    internal Exception? Failure
    {
        get { lock (events) return failure; }
    }

    // Latch a defect, so the arm fails closed even if a framework swallows the exception.
    internal Exception Fail(Exception error)
    {
        lock (events) failure ??= error;
        return error;
    }

    private static string Method(OperationKind kind) => $"{kind}Async";

    public Task<string> ReadAsync(string operation, Func<CancellationToken, Task<string>> read, string agent = "agent") =>
        DispatchAsync(operation, OperationKind.Read, async ct => new Receipt<string>(await read(ct), false), agent, value => value);

    /// <summary>
    /// Observe a read. A <c>replace</c> fault skips <paramref name="read"/> and returns <paramref name="replacement"/>
    /// applied to the fault's label. A replacement that throws is a host defect: the arm ends as Infrastructure Error.
    /// </summary>
    public Task<T> ReadAsync<T>(string operation, Func<CancellationToken, Task<T>> read,
        Func<string, T> replacement, string agent = "agent") =>
        DispatchAsync(operation, OperationKind.Read, async ct => new Receipt<T>(await read(ct), false), agent, replacement);

    public Task<T> CallAsync<T>(string operation, Func<CancellationToken, Task<T>> call, string agent = "agent") =>
        DispatchAsync(operation, OperationKind.Call, async ct => new Receipt<T>(await call(ct), false), agent);

    public Task<T> WriteAsync<T>(string operation, Func<CancellationToken, Task<Receipt<T>>> write, string agent = "agent") =>
        DispatchAsync(operation, OperationKind.Write, write, agent);

    private async Task<T> DispatchAsync<T>(string operation, OperationKind kind, Func<CancellationToken, Task<Receipt<T>>> invoke,
        string agent, Func<string, T>? replace = null)
    {
        if (executing.Value)
            throw Fail(new InvalidOperationException($"Operation '{operation}' was called inside another operation."));
        if (!target.Operations.TryGetValue(operation, out var registered))
            throw Fail(new InvalidOperationException(
                $"Operation '{operation}' is not registered; add it to the target's operations as {kind}."));
        if (registered != kind)
            throw Fail(new InvalidOperationException(
                $"Operation '{operation}' is registered as {registered}; call {Method(registered)} for it, not {Method(kind)}."));
        Experiment.ValidateLabel(agent);
        lock (events)
            if (completed) throw new InvalidOperationException("Trial has ended.");
        await gate.WaitAsync(cancellation).ConfigureAwait(false);
        executing.Value = true;
        try
        {
            var eligible = Enter(operation, agent);
            int? loss = null;
            foreach (var index in eligible)
            {
                var fault = experiment.Faults[index];
                if (fault.Kind == "response_loss")
                {
                    loss ??= index;
                    continue;
                }
                Apply(index, agent);
                switch (fault.Kind)
                {
                    case "delay":
                        await Task.Delay(fault.Ms!.Value, cancellation).ConfigureAwait(false);
                        break;
                    case "replace":
                        try
                        {
                            return replace!(fault.Value!);
                        }
                        catch (Exception error)
                        {
                            Fail(error);
                            throw;
                        }
                    case "timeout" or "fail":
                        throw new InjectedFault(fault.Kind);
                    default:
                        var context = new FaultContext(fault, Number, index + 1, schedule.Calls, agent);
                        FaultEffect effect;
                        try
                        {
                            effect = await handlers[fault.Kind](context, cancellation).ConfigureAwait(false);
                        }
                        catch (OperationCanceledException) when (cancellation.IsCancellationRequested) { throw; }
                        catch (Exception error)
                        {
                            Fail(error);
                            throw;
                        }
                        if (effect == FaultEffect.Fail) throw new InjectedFault(fault.Kind);
                        if (effect != FaultEffect.Continue)
                            throw Fail(new InvalidOperationException(
                                $"The handler for '{fault.Kind}' must return FaultEffect.Continue or FaultEffect.Fail."));
                        break;
                }
                EnsureActive();
            }
            cancellation.ThrowIfCancellationRequested();
            var receipt = await invoke(cancellation).ConfigureAwait(false);
            if (receipt.Committed)
            {
                lock (events)
                {
                    Record("commit", operation, agent);
                    if (loss is int index)
                    {
                        Apply(index, agent);
                        throw new InjectedFault("response_loss");
                    }
                }
            }
            return receipt.Value;
        }
        finally
        {
            executing.Value = false;
            gate.Release();
        }
    }

    private List<int> Enter(string operation, string agent)
    {
        lock (events)
        {
            EnsureActive();
            if (schedule.Calls == experiment.MaxCalls || events.Count > 2028) Stop();
            Record("call", operation, agent);
            return schedule.Enter(operation, agent);
        }
    }

    private void Apply(int index, string agent)
    {
        schedule.Applications[index]++;
        Record("inject", experiment.Faults[index].Kind, agent, index + 1);
    }

    private void Record(string kind, string name, string agent, int rule = 0)
    {
        lock (events)
        {
            if (events.Count == 2048) Stop();
            events.Add(new(events.Count + 1, kind, name, agent, rule));
        }
    }

    internal void EnsureActive()
    {
        token.ThrowIfCancellationRequested();
        if (completed) throw new InvalidOperationException("Trial has ended.");
        if (stopped || Environment.GetEnvironmentVariable("PERTURB_STOP") == "1" || stop?.Invoke() == true) Stop();
    }

    internal async Task CompleteAsync()
    {
        Task[] pending;
        lock (events)
        {
            completed = true;
            pending = children.ToArray();
        }
        if (pending.Length > 0)
        {
            bool unjoined = pending.Any(t => !t.IsCompleted);
            if (unjoined) source.Cancel();
            bool failed = false;
            try { await Task.WhenAll(pending).ConfigureAwait(false); }
            catch (Exception) { failed = true; }
            lock (events)
            {
                token.ThrowIfCancellationRequested();
                // An abort takes precedence over the child failures it causes.
                if (stopped) Stop();
                if (unjoined || failed) throw new InvalidOperationException("Await successful trial children before returning.");
            }
        }
        // A host must join its own work. Drain any admitted operations before disposal;
        // never accept measurements returned while one of them was still running.
        bool outstanding = !gate.Wait(0);
        if (outstanding) await gate.WaitAsync().ConfigureAwait(false);
        try
        {
            lock (events)
            {
                token.ThrowIfCancellationRequested();
                if (stopped || Environment.GetEnvironmentVariable("PERTURB_STOP") == "1" || stop?.Invoke() == true) Stop();
                if (outstanding) throw new InvalidOperationException("Scenario did not await its operations.");
            }
        }
        finally { gate.Release(); }
    }

    /// <summary>Deadline: cancel the arm, allow a short grace period, then abandon whatever still runs.</summary>
    internal async Task ExpireAsync(Task execution)
    {
        Task[] pending;
        lock (events)
        {
            stopped = true;
            completed = true;
            pending = [execution, .. children];
        }
        source.Cancel();
        var all = Task.WhenAll(pending);
        try { await all.WaitAsync(TimeSpan.FromSeconds(1)).ConfigureAwait(false); }
        catch (Exception) { Runner.Observe(all); }
        lock (events) final = events.ToArray();
    }

    internal IReadOnlyList<TraceEvent> Events => final is { } snapshot ? Array.AsReadOnly(snapshot) : events.AsReadOnly();
}
