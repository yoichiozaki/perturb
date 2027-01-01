using System.Collections.Frozen;
using System.Diagnostics.CodeAnalysis;
using System.Runtime.ExceptionServices;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

public sealed record TraceEvent(int Seq, string Kind, string Name, string Agent, int Rule)
{
    /// <summary>
    /// In <see cref="Experiment.V3"/> records only: the seq of the call event an injection or commit belongs to.
    /// </summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    [JsonConverter(typeof(Stated.Integer))]
    public int? Call { get; init; }

    /// <summary>In <see cref="Experiment.V3"/> records only: whether an injection ended its call.</summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    [JsonConverter(typeof(Stated.Flag))]
    public bool? Stop { get; init; }

    /// <summary>
    /// In <see cref="Experiment.V3"/> records only: what an injection did to its call, <c>applied</c>,
    /// <c>ineffective</c> or <c>unknown</c>.
    /// </summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    [JsonConverter(typeof(Stated.Text))]
    public string? Exposure { get; init; }

    /// <summary>
    /// In <see cref="Experiment.V3"/> records only: <c>true</c> on a call made inside a gather with another member,
    /// where a deferral can let another call go first; absent otherwise.
    /// </summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    [JsonConverter(typeof(Stated.Flag))]
    public bool? Gather { get; init; }

    /// <summary>
    /// In records of a <see cref="Experiment.V3"/> definition that declares domains only (ADR 0030): the arm's virtual
    /// clock, in milliseconds, when the event was recorded.
    /// </summary>
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    [JsonConverter(typeof(Stated.Integer))]
    public int? Time { get; init; }
}

// A record omits an event field it does not state and never writes null, so readers refuse null there, as the Python
// reader does, instead of reading it as absent. The serializer passes a FormatException through unchanged.
internal static class Stated
{
    internal sealed class Integer : JsonConverter<int?>
    {
        public override bool HandleNull => true;

        public override int? Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options) =>
            reader.TokenType == JsonTokenType.Number && reader.TryGetInt32(out int value) ? value
                : throw new FormatException("An event field a record states is an integer, never null.");

        public override void Write(Utf8JsonWriter writer, int? value, JsonSerializerOptions options) =>
            writer.WriteNumberValue(value ?? throw new InvalidOperationException("A stated field is never null."));
    }

    internal sealed class Flag : JsonConverter<bool?>
    {
        public override bool HandleNull => true;

        public override bool? Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options) =>
            reader.TokenType is JsonTokenType.True or JsonTokenType.False ? reader.GetBoolean()
                : throw new FormatException("An event field a record states is true or false, never null.");

        public override void Write(Utf8JsonWriter writer, bool? value, JsonSerializerOptions options) =>
            writer.WriteBooleanValue(value ?? throw new InvalidOperationException("A stated field is never null."));
    }

    internal sealed class Text : JsonConverter<string?>
    {
        public override bool HandleNull => true;

        public override string? Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options) =>
            reader.TokenType == JsonTokenType.String ? reader.GetString()
                : throw new FormatException("An event field a record states is a string, never null.");

        public override void Write(Utf8JsonWriter writer, string? value, JsonSerializerOptions options) =>
            writer.WriteStringValue(value ?? throw new InvalidOperationException("A stated field is never null."));
    }
}
/// <summary>
/// What a custom fault handler knows: the fault, the trial number, the 1-based rule index in the definition, the
/// arm's global call number (counting every operation) and the agent. The handler runs inside the operation call.
/// </summary>
public sealed record FaultContext(Fault Fault, int Trial, int Rule, int Call, string Agent)
{
    /// <summary>
    /// The call's attempt, <see cref="Perturb.Trial.Attempt"/> inside it. A handler that returns
    /// <see cref="FaultEffect.Continue"/> leaves the effect to an adapter, which reports with
    /// <see cref="Perturb.Trial.Expose"/> whether it changed anything.
    /// </summary>
    public int Attempt { get; init; }
}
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

/// <summary>
/// Thrown by a replacement, or the fixture it calls, when the value it would return equals what the real read returns.
/// A perturb.dev/v3alpha1 record then states the <c>replace</c> ineffective, and the call goes on to its later rules
/// and its read (ADR 0073); a v1 arm ends as Infrastructure Error.
/// </summary>
public sealed class UnchangedException : Exception
{
    public UnchangedException() : base("The replacement equals the real value.") { }
}

internal sealed class Schedule(Experiment experiment, int trial, bool enabled)
{
    private readonly int[] invocations = new int[experiment.Faults.Count];
    internal int[] Applications { get; } = new int[experiment.Faults.Count];
    internal HashSet<string> Marks { get; } = [];
    internal int Calls { get; private set; }
    // v3alpha1 consumes a response_loss limit when the write commits, not when it is called, so deferred writes
    // cannot exceed it.
    internal bool AtCommit { get; } = experiment.ApiVersion == Experiment.V3;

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
                && (Applications[i] < fault.Limit || (AtCommit && fault.Kind == "response_loss"))
                && (experiment.Seed + trial * 1009 + (i + 1) * 9176 + Calls * 7919) % 10000 < fault.Chance)
                eligible.Add(i);
        }
        return eligible;
    }

    /// <summary>The response_loss rule a committing call applies, if any.</summary>
    internal int? Lost(IEnumerable<int> eligible)
    {
        foreach (int i in eligible)
            if (experiment.Faults[i].Kind == "response_loss" && (!AtCommit || Applications[i] < experiment.Faults[i].Limit))
                return i;
        return null;
    }

    // Outages (ADR 0030). The arm's virtual clock in milliseconds, the outages that are down with the time each began,
    // and those that ended. Each method returns the transitions it makes, in the order they are recorded.
    internal int Clock { get; set; }
    private readonly Dictionary<int, int> down = [];
    private readonly HashSet<int> over = [];
    private readonly IReadOnlyList<Fault> rules = enabled ? experiment.Faults : [];
    private readonly FrozenDictionary<string, FrozenSet<string>> members = experiment.Domains.ToFrozenDictionary(
        d => d.Name, d => d.Operations.ToFrozenSet(StringComparer.Ordinal), StringComparer.Ordinal);

    internal sealed record Transition(string Kind, int Rule, int Time);

    private Transition Release(int index)
    {
        down.Remove(index);
        over.Add(index);
        return new("release", index, Clock);
    }

    // Begin each outage that is due: not yet begun, its mark recorded and the arm's next call inside its window.
    private List<Transition> Begin()
    {
        List<Transition> begun = [];
        for (int i = 0; i < rules.Count; i++)
        {
            var f = rules[i];
            if (f.Kind == "outage" && !down.ContainsKey(i) && !over.Contains(i) && (f.After is null || Marks.Contains(f.After))
                && f.Start <= Calls + 1 && Calls + 1 <= f.End)
            {
                down[i] = Clock;
                begun.Add(new("outage", i, Clock));
            }
        }
        return begun;
    }

    /// <summary>At the start of the arm.</summary>
    internal List<Transition> Opening() => Begin();

    /// <summary>After a mark: the outages it ends, then those it begins.</summary>
    internal List<Transition> Marked(string name)
    {
        Marks.Add(name);
        var ended = down.Keys.Order().Where(i => rules[i].Until == name).ToList().Select(Release).ToList();
        return [.. ended, .. Begin()];
    }

    /// <summary>Before a call: the outages whose window it leaves, then those whose window it enters.</summary>
    internal List<Transition> Entering()
    {
        var ended = down.Keys.Order().Where(i => rules[i].End < Calls + 1).ToList().Select(Release).ToList();
        return [.. ended, .. Begin()];
    }

    /// <summary>The first outage that is down and takes down the operation.</summary>
    internal int? Covering(string operation)
    {
        foreach (int i in down.Keys.Order())
            if (members[rules[i].Domain!].Contains(operation)) return i;
        return null;
    }

    /// <summary>After an outage fails a call: its release if that was its last.</summary>
    internal List<Transition> Struck(int index) =>
        down.ContainsKey(index) && Applications[index] >= rules[index].Limit ? [Release(index)] : [];

    /// <summary>The next timed release, earliest first.</summary>
    internal (int Time, int Rule)? Due()
    {
        (int Time, int Rule)? next = null;
        foreach (var (i, begun) in down)
            if (rules[i].Ms is int ms && (next is not { } best || (begun + ms, i).CompareTo(best) < 0))
                next = (begun + ms, i);
        return next;
    }

    /// <summary>Release a timed outage at its time, which <see cref="Due"/> gave.</summary>
    internal Transition Lapse(int time, int index)
    {
        Clock = time;
        return Release(index);
    }
}

internal sealed record Membership(Group Group, int Index);

/// <summary>
/// What exploration may place at one call: whether another member of its gather could go first, the custom kinds its
/// adapter offers, and whether it committed. A v3alpha1 record shows the gather (<see cref="TraceEvent.Gather"/>) and
/// the commit (the <see cref="TraceEvent.Call"/> of a commit event); a v1 record shows neither, and no record shows the
/// offers.
/// </summary>
internal sealed class CallFacts(bool concurrent, IReadOnlySet<string> offers)
{
    public bool Concurrent { get; } = concurrent;

    public IReadOnlySet<string> Offers { get; } = offers;

    public bool Committed { get; set; }
}

/// <summary>
/// Turns for the members of one <see cref="Trial.GatherAsync{T}"/>. An operation of a member starts only when no member
/// runs code: every member waits for an operation, is deferred, sleeps on the arm's clock or has finished. The
/// lowest-numbered waiting member goes first; when none waits, the clock advances to the earliest wake-up, ties in the
/// order the waits began, and that member goes (ADR 0065); when none sleeps, deferred members resume in the order they
/// were deferred. So the order of operations and the time of every event do not depend on timing.
/// </summary>
/// <remarks>
/// The group shares the arm's lock (<paramref name="sync"/>), because waking a sleeper moves the arm's clock and a
/// wait on the clock reads the wake-ups: one lock cannot be taken in two orders. <paramref name="wake"/> moves the clock
/// to a wake-up, recording the timed releases it passes; <paramref name="arm"/> is the arm's token, whose cancellation
/// cancels every wait.
/// </remarks>
internal sealed class Group(int size, object sync, CancellationToken arm, Action<int> wake)
{
    internal enum State { Running, Waiting, Deferred, Sleeping, Done }

    private readonly State[] state = new State[size];
    private readonly bool[] busy = new bool[size];
    private readonly TaskCompletionSource?[] turns = new TaskCompletionSource?[size];
    private readonly CancellationToken[] tokens = new CancellationToken[size];
    private readonly List<int> deferred = [];
    // The members that sleep on the arm's clock: (wake-up time, order).
    private readonly Dictionary<int, (int Time, int Order)> sleeping = [];

    internal int Size => state.Length;

    // Mark a member busy with an operation; false when it already runs or waits for one.
    internal bool Begin(int member)
    {
        lock (sync)
        {
            if (state[member] != State.Running || busy[member]) return false;
            busy[member] = true;
            return true;
        }
    }

    internal void End(int member)
    {
        lock (sync) busy[member] = false;
    }

    // Whether every other member has finished, so that a deferral of this member has nothing to let go first (#106).
    internal bool Alone(int member)
    {
        lock (sync)
        {
            for (int i = 0; i < state.Length; i++)
                if (i != member && state[i] != State.Done) return false;
            return true;
        }
    }

    // The earliest time a sleeping member wakes up.
    internal int? Earliest()
    {
        lock (sync) return sleeping.Count == 0 ? null : sleeping.Values.Min(s => s.Time);
    }

    internal async Task WaitAsync(int member, State kind, CancellationToken cancellationToken,
        (int Time, int Order)? wakeup = null)
    {
        var turn = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        lock (sync)
        {
            state[member] = kind;
            turns[member] = turn;
            tokens[member] = cancellationToken;
            if (kind == State.Deferred) deferred.Add(member);
            if (wakeup is { } at) sleeping[member] = at;
            Pump();
        }
        try { await turn.Task.WaitAsync(cancellationToken).ConfigureAwait(false); }
        catch (OperationCanceledException)
        {
            lock (sync)
            {
                if (ReferenceEquals(turns[member], turn))
                {
                    turns[member] = null;
                    deferred.Remove(member);
                    sleeping.Remove(member);
                    if (state[member] == kind) state[member] = State.Running;
                    Pump();
                }
            }
            throw;
        }
    }

    internal void Finish(int member)
    {
        lock (sync)
        {
            state[member] = State.Done;
            turns[member] = null;
            deferred.Remove(member);
            sleeping.Remove(member);
            Pump();
        }
    }

    private void Pump()
    {
        if (Array.IndexOf(state, State.Running) >= 0) return;
        int member = Array.IndexOf(state, State.Waiting);
        if (member < 0) member = Woken();
        if (member < 0)
        {
            if (deferred.Count == 0) return;
            member = deferred[0];
            deferred.RemoveAt(0);
        }
        state[member] = State.Running;
        var turn = turns[member];
        turns[member] = null;
        turn?.TrySetResult();
    }

    // The sleeping member that wakes first, ties in the order its wait began, once the clock has moved to its wake-up;
    // -1 when none sleeps. A member whose wait was cancelled leaves by itself.
    private int Woken()
    {
        int earliest = -1;
        foreach (var (m, at) in sleeping)
            if (!arm.IsCancellationRequested && !tokens[m].IsCancellationRequested
                && (earliest < 0 || at.CompareTo(sleeping[earliest]) < 0))
                earliest = m;
        if (earliest < 0) return -1;
        int time = sleeping[earliest].Time;
        sleeping.Remove(earliest);
        wake(time);
        return earliest;
    }
}

public sealed class Trial
{
    // Waits on an arm's clock beyond this stop the arm, so that a loop of waits ends instead of spinning (ADR 0065).
    private const int WaitLimit = 4096;

    private readonly Experiment experiment;
    private readonly ScenarioRegistry.Target target;
    private readonly IReadOnlyDictionary<string, FaultHandler> handlers;
    private readonly Func<bool>? stop;
    private readonly CancellationToken token;
    private readonly CancellationTokenSource source;
    private readonly CancellationToken cancellation;
    private readonly Schedule schedule;
    private readonly List<TraceEvent> events = [];
    // Facts about each call, by the seq of its call event, for exploration.
    private readonly Dictionary<int, CallFacts> facts = [];
    // Facts the host reported about its system of record (ADR 0026).
    private readonly List<Fact> observed = [];
    // Injections whose handler continued, by attempt and rule: the index of the inject event that waits for an adapter
    // to report its exposure.
    private readonly Dictionary<(int Attempt, int Rule), int> open = [];
    private readonly List<Task> children = [];
    private readonly List<Task> memberTasks = [];
    // Every signal this arm raised, by identity: only these may escape as an unhandled fault (R-OUT-6).
    private readonly HashSet<Exception> signals = new(ReferenceEqualityComparer.Instance);
    private readonly SemaphoreSlim gate = new(1, 1);
    private readonly AsyncLocal<int> executing = new();
    // The calls whose operation has not returned. A task forked inside an operation keeps its call, but names it in a
    // fact only while it runs.
    private readonly HashSet<int> runningCalls = [];
    // The requests late injections hold, in the order their calls were admitted (ADR 0064).
    private readonly List<Late> holding = [];
    private readonly AsyncLocal<Membership?> member = new();
    // Whether the running code is a forked task, which cannot wait on the arm's clock outside an operation.
    private readonly AsyncLocal<bool> forked = new();
    // The gathers running now, whose members can sleep on the clock; how many waits on the clock the arm made; and the
    // order of the wake-ups registered so far, which breaks ties (ADR 0065).
    private readonly List<Group> groups = [];
    private int waits;
    private int order;
    private int members;
    private bool stopped;
    // The call cap stopped the arm (R-SCHED-10), not the host (#77).
    private bool capped;
    private bool deadlineExpired;
    private bool completed;
    // A cancelled request left its call owing an injection (#48).
    private bool interrupted;
    private Exception? failure;
    private TraceEvent[]? final;

    public int Number { get; }
    public string Arm { get; }

    /// <summary>
    /// The run's seed. With <see cref="Number"/> it lets a host seed a stand-in for a model or service, so that a
    /// record reproduces its draws.
    /// </summary>
    public int Seed => experiment.Seed;

    /// <summary>Registered boundaries, for adapters that route framework calls.</summary>
    public IReadOnlyDictionary<string, OperationKind> Operations => target.Operations;

    /// <summary>
    /// The attempt the current operation belongs to: the seq of its call event, or null outside an operation. A
    /// simulator can store it with an effect so that a check can tell which attempt changed its state.
    /// </summary>
    public int? Attempt => executing.Value == 0 ? null : executing.Value;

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
        Clock = new(this);
        Transitions(schedule.Opening());
    }

    /// <summary>The arm's virtual clock (ADR 0030).</summary>
    public VirtualClock Clock { get; }

    /// <summary>Linked to the host token; also cancelled when the arm deadline elapses.</summary>
    internal CancellationToken Cancellation => cancellation;

    public void Mark(string name, string agent = "agent")
    {
        lock (events)
        {
            EnsureActive();
            Labelled(name);
            Labelled(agent);
            Record("mark", name, agent);
            Transitions(schedule.Marked(name));
        }
    }

    // The virtual time an event records now.
    internal int Now
    {
        get { lock (events) return schedule.Clock; }
    }

    // Record the outages that began or ended (ADR 0030).
    private void Transitions(List<Schedule.Transition> made)
    {
        lock (events)
            foreach (var t in made) Record(t.Kind, experiment.Faults[t.Rule].Domain!, "perturb", t.Rule + 1);
    }

    // Advance the arm's clock, recording each timed release on the way. Past the clock's limit the arm stops. Passing
    // the wake-up of a sleeping gather member is a host defect: that member would wake late (ADR 0065).
    private void Advance(int milliseconds)
    {
        lock (events)
        {
            long target = (long)schedule.Clock + milliseconds;
            if (target > Experiment.ClockLimit) Stop();
            if (groups.Any(g => g.Earliest() is int wakeup && wakeup < target))
                throw Fail(new InvalidOperationException(
                    "A wait on the arm's clock would pass the wake-up of a sleeping gather member."));
            Wake((int)target);
        }
    }

    // Move the clock to target, recording the timed releases it passes at their own times.
    private void Wake(int target)
    {
        lock (events)
        {
            while (schedule.Due() is { } due && due.Time <= target) Transitions([schedule.Lapse(due.Time, due.Rule)]);
            schedule.Clock = target;
        }
    }

    // A wake-up milliseconds from now and the order it was registered in. One past the clock's limit stops the arm at
    // once.
    private (int Time, int Order) Wakeup(int milliseconds)
    {
        lock (events)
        {
            long wakeup = (long)schedule.Clock + milliseconds;
            if (wakeup > Experiment.ClockLimit) Stop();
            return ((int)wakeup, ++order);
        }
    }

    internal async Task SleepAsync(int milliseconds, CancellationToken cancellationToken)
    {
        lock (events) EnsureActive();
        if (milliseconds is < 0 or > Experiment.ClockLimit)
            throw Fail(new ArgumentOutOfRangeException(nameof(milliseconds), $"Wait 0 to {Experiment.ClockLimit} virtual milliseconds."));
        lock (events)
            if (++waits > WaitLimit) Stop();
        // A gather member in a definition with domains sleeps until every member waits: the group then wakes the
        // earliest (ADR 0065). A forked task could record events while it sleeps, so their times would depend on timing.
        bool spawned;
        lock (events) spawned = forked.Value || children.Any(t => !t.IsCompleted);
        if (executing.Value == 0 && member.Value is { } sleeper && experiment.Timed && !spawned)
        {
            var wakeup = Wakeup(milliseconds);
            using var linked = cancellationToken.CanBeCanceled
                ? CancellationTokenSource.CreateLinkedTokenSource(cancellation, cancellationToken)
                : null;
            await sleeper.Group.WaitAsync(sleeper.Index, Group.State.Sleeping, linked?.Token ?? cancellation, wakeup)
                .ConfigureAwait(false);
            lock (events) EnsureActive();
            return;
        }
        // Outside an operation, other running work could record events before or after the wait, so the time of its
        // events would depend on timing.
        bool running;
        lock (events) running = children.Any(t => !t.IsCompleted) || memberTasks.Any(t => !t.IsCompleted);
        if (executing.Value == 0 && (member.Value is not null || forked.Value || running))
            throw Fail(new InvalidOperationException(
                "Wait on the arm's clock outside an operation only when no forked task can run, from a gather member " +
                "only in a definition with domains, and from the scenario only when no gather member can run."));
        Advance(milliseconds);
        await Task.Yield();
        lock (events) EnsureActive();
        cancellationToken.ThrowIfCancellationRequested();
        cancellation.ThrowIfCancellationRequested();
    }

    // The arm's stop, or a cancellation of the request itself, is not an outcome of an exchange: an adapter leaves the
    // effects of an interrupted request unknown.
    internal static bool Interrupted(Exception error, CancellationToken cancellationToken) =>
        error is ExperimentStoppedException
        || (error is OperationCanceledException && cancellationToken.IsCancellationRequested);

    /// <summary>
    /// Report what a custom effect did after its handler returned <see cref="FaultEffect.Continue"/>:
    /// <paramref name="applied"/> if it changed what the agent received, false if it changed nothing, as a rewrite of a
    /// response that has nothing to rewrite. <paramref name="attempt"/> and <paramref name="rule"/> name the injection,
    /// as its <see cref="FaultContext"/> does. A <see cref="Experiment.V3"/> record states the answer; an injection
    /// nobody reports stays <c>unknown</c>. Reporting an injection that does not wait for a report is a host defect:
    /// the arm ends as Infrastructure Error.
    /// </summary>
    public void Expose(int attempt, int rule, bool applied)
    {
        lock (events)
        {
            EnsureActive();
            if (!open.Remove((attempt, rule), out int index))
                throw Fail(new InvalidOperationException(
                    $"No injection of rule {rule} into attempt {attempt} waits for its exposure."));
            Exposed(index, applied ? "applied" : "ineffective");
        }
    }

    // Expose unless the arm has ended, reached its deadline or is stopping: then the report is dropped and the effect
    // stays unknown.
    internal bool TryExpose(int attempt, int rule, bool applied)
    {
        lock (events)
        {
            // The arm's token is cancelled at its deadline, at a stop and at the caller's cancellation, before the arm
            // ends: a body disposed as the token cancels is dropped too.
            if (completed || cancellation.IsCancellationRequested) return false;
            if (stopped || Environment.GetEnvironmentVariable("PERTURB_STOP") == "1" || stop?.Invoke() == true)
                return false;
            Expose(attempt, rule, applied);
            return true;
        }
    }

    private void Exposed(int index, string exposure)
    {
        lock (events)
            if (schedule.AtCommit) events[index] = events[index] with { Exposure = exposure };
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
            Labelled(name);
            Labelled(agent);
            Record("note", name, agent);
        }
    }

    /// <summary>
    /// Report a fact of the system of record, such as a posted hold or a complete ledger, for the definition's fact
    /// checks (<see cref="Experiment.V3"/>, ADR 0026). The record anchors it after the events recorded so far and
    /// names the call whose operation reports it, or none outside an operation. A
    /// definition without declared facts records none, so one simulator serves v1 definitions too. A fact the
    /// definition does not allow (an undeclared role, a slot outside its range, a second seal, a fact after the seal that
    /// closes it, or more than 64 in an arm) is a host defect: the arm ends as Infrastructure Error.
    /// </summary>
    public void Observe(Fact fact) => Capture(anchor =>
    {
        if (fact is not { Anchor: 0, Call: 0 }) throw new FormatException("Report a Fact without an anchor or a call.");
        fact.Check(_ => { });
        if (experiment.Facts.Count == 0 && experiment.Profile is null) return;
        Obligations.Admit(experiment, observed, fact);
        int call = executing.Value;
        observed.Add(fact with { Anchor = anchor, Call = runningCalls.Contains(call) ? call : 0 });
    });

    // The profile of the definition the arm runs, for a profile's built-in simulation (ADR 0028).
    internal ProfileCase? Profile => experiment.Profile;

    /// <summary>The facts reported so far.</summary>
    internal IReadOnlyList<Fact> Observed
    {
        get { lock (events) return Array.AsReadOnly(observed.ToArray()); }
    }

    public Task Fork(Func<CancellationToken, Task> work)
    {
        lock (events)
        {
            EnsureActive();
            if (children.Count + members >= 256) Stop();
            var child = Task.Run(() =>
            {
                forked.Value = true;
                return work(cancellation);
            }, cancellation);
            children.Add(child);
            return child;
        }
    }

    /// <summary>
    /// Run <paramref name="works"/> at once and return their results in order. Perturb chooses the order of their
    /// operations: an operation starts only when every other member waits for one or has finished, and the first
    /// member goes first, so without a fault the members' operations run as if one member ran after another.
    /// <c>defer</c> makes an operation wait until no other member runs or waits for an operation. Every member runs to
    /// its end; then the first member's exception, in member order, is thrown. A member cannot run another gather or
    /// two operations at once.
    /// </summary>
    public async Task<T[]> GatherAsync<T>(params Func<CancellationToken, Task<T>>[] works)
    {
        ArgumentNullException.ThrowIfNull(works);
        if (member.Value is not null)
            throw Fail(new InvalidOperationException("GatherAsync cannot run inside a member of a gather."));
        lock (events)
        {
            EnsureActive();
            if (children.Count + members + works.Length > 256) Stop();
            members += works.Length;
        }
        var group = new Group(works.Length, events, cancellation, Wake);
        var tasks = new Task<T>[works.Length];
        lock (events) groups.Add(group);
        try
        {
            for (int i = 0; i < works.Length; i++) tasks[i] = MemberAsync(group, i, works[i]);
            lock (events) memberTasks.AddRange(tasks);
            try { await Task.WhenAll(tasks).ConfigureAwait(false); }
            catch (Exception) { }
        }
        finally
        {
            lock (events) groups.Remove(group);
        }
        lock (events)
            if (stopped || tasks.Any(t => t.Exception?.InnerException is ExperimentStoppedException)) Stop();
        foreach (var task in tasks) await task.ConfigureAwait(false);
        return [.. tasks.Select(t => t.Result)];
    }

    /// <inheritdoc cref="GatherAsync{T}(Func{CancellationToken, Task{T}}[])"/>
    public Task GatherAsync(params Func<CancellationToken, Task>[] works)
    {
        ArgumentNullException.ThrowIfNull(works);
        return GatherAsync(works.Select(work => (Func<CancellationToken, Task<bool>>)(async ct =>
        {
            await work(ct).ConfigureAwait(false);
            return true;
        })).ToArray());
    }

    // What a port needs to run the tool calls of one model answer as a gather (ADR 0067): the arm's lock, the running
    // code's membership, and a group that joins the gathers running now.
    internal object Sync => events;

    internal Membership? Membership
    {
        get => member.Value;
        set => member.Value = value;
    }

    internal Group Join(int size)
    {
        lock (events)
        {
            var group = new Group(size, events, cancellation, Wake);
            groups.Add(group);
            return group;
        }
    }

    internal void Leave(Group group)
    {
        lock (events) groups.Remove(group);
    }

    private async Task<T> MemberAsync<T>(Group group, int index, Func<CancellationToken, Task<T>> work)
    {
        member.Value = new(group, index);
        try { return await work(cancellation).ConfigureAwait(false); }
        finally { group.Finish(index); }
    }

    /// <summary>Abort the arm: cancel its token, which managed children receive, and throw.</summary>
    [DoesNotReturn]
    public void Stop()
    {
        lock (events) stopped = true;
        try { Runner.Observe(source.CancelAsync()); }
        catch (ObjectDisposedException) { }
        throw new ExperimentStoppedException();
    }

    internal bool Stopped
    {
        get { lock (events) return stopped; }
    }

    internal bool Capped
    {
        get { lock (events) return capped; }
    }

    internal bool DeadlineExpired
    {
        get { lock (events) return deadlineExpired; }
    }

    internal void CancelFromDeadline()
    {
        lock (events) deadlineExpired = true;
        try { Runner.Observe(source.CancelAsync()); }
        catch (ObjectDisposedException) { }
    }

    /// <summary>The first host or adapter defect in this arm; the arm ends as Infrastructure Error.</summary>
    internal Exception? Failure
    {
        get { lock (events) return failure; }
    }

    /// <summary>
    /// What an attached agent's request handler raised, for the row's error in memory only: the harness records the
    /// failure as a missing answer.
    /// </summary>
    internal Exception? Cause { get; set; }

    // Latch a defect, so the arm fails closed even if a framework swallows the exception. An exception the host raised
    // is not authored: a summary names its type and not its message (ADR 0050).
    internal Exception Fail(Exception error, bool authored = true)
    {
        if (authored) Authored.By(error);
        lock (events) failure ??= error;
        return error;
    }

    // A label the record can hold. Refusing one is a host defect: a framework that turned the exception into a tool
    // error would keep the call out of the record, and the arm could pass.
    private string Labelled(string value)
    {
        try { return Experiment.ValidateLabel(value); }
        catch (Exception error) when (error is FormatException or ArgumentNullException) { throw Fail(error); }
    }

    private InjectedFault Signal(string kind)
    {
        var signal = Authored.By(new InjectedFault(kind));
        lock (signals) signals.Add(signal);
        return signal;
    }

    /// <summary>
    /// Whether an exception that left the scenario is an unhandled fault: a signal this arm raised, or an aggregate
    /// whose leaves all are (R-OUT-6). <c>Task.WhenAll(...).Result</c> wraps the signal in an aggregate; a signal the
    /// arm did not raise is the host's own error.
    /// </summary>
    internal bool Escaped(Exception error)
    {
        if (error is AggregateException aggregate)
        {
            var leaves = aggregate.Flatten().InnerExceptions;
            return leaves.Count > 0 && leaves.All(Escaped);
        }
        lock (signals) return signals.Contains(error);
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

    // A call whose adapter can apply the custom fault kinds in offers, for exploration to try there.
    internal Task<T> CallAsync<T>(string operation, Func<CancellationToken, Task<T>> call, string agent,
        IReadOnlySet<string>? offers, CancellationToken requestToken = default) =>
        DispatchAsync(operation, OperationKind.Call, async ct => new Receipt<T>(await call(ct), false), agent,
            offers: offers, requestToken: requestToken);

    public Task<T> WriteAsync<T>(string operation, Func<CancellationToken, Task<Receipt<T>>> write, string agent = "agent") =>
        DispatchAsync(operation, OperationKind.Write, write, agent);

    // A read or a write whose adapter can apply the custom fault kinds in offers, for exploration to try there.
    internal Task<T> ReadAsync<T>(string operation, Func<CancellationToken, Task<T>> read, Func<string, T> replacement,
        string agent, IReadOnlySet<string>? offers, CancellationToken requestToken = default) =>
        DispatchAsync(operation, OperationKind.Read, async ct => new Receipt<T>(await read(ct), false), agent, replacement,
            offers, requestToken);

    internal Task<T> WriteAsync<T>(string operation, Func<CancellationToken, Task<Receipt<T>>> write, string agent,
        IReadOnlySet<string>? offers, CancellationToken requestToken = default) =>
        DispatchAsync(operation, OperationKind.Write, write, agent, offers: offers, requestToken: requestToken);

    private async Task<T> DispatchAsync<T>(string operation, OperationKind kind, Func<CancellationToken, Task<Receipt<T>>> invoke,
        string agent, Func<string, T>? replace = null, IReadOnlySet<string>? offers = null,
        CancellationToken requestToken = default)
    {
        Labelled(agent);
        if (executing.Value != 0)
            throw Fail(new InvalidOperationException($"Operation '{operation}' was called inside another operation."));
        if (!target.Operations.TryGetValue(operation, out var registered))
            throw Fail(new InvalidOperationException(
                $"Operation '{operation}' is not registered; add it to the target's operations as {kind}."));
        if (registered != kind)
            throw Fail(new InvalidOperationException(
                $"Operation '{operation}' is registered as {registered}; call {Method(registered)} for it, not {Method(kind)}."));
        lock (events)
            if (completed) throw Fail(new InvalidOperationException("Trial has ended."));
        using var linked = requestToken.CanBeCanceled
            ? CancellationTokenSource.CreateLinkedTokenSource(cancellation, requestToken)
            : null;
        var effective = linked?.Token ?? cancellation;
        effective.ThrowIfCancellationRequested();
        var membership = member.Value;
        if (membership is { } busy && !busy.Group.Begin(busy.Index))
            throw Fail(new InvalidOperationException("A member of GatherAsync runs one operation at a time."));
        try
        {
            if (membership is { } turn)
                await turn.Group.WaitAsync(turn.Index, Group.State.Waiting, effective).ConfigureAwait(false);
            await gate.WaitAsync(effective).ConfigureAwait(false);
            bool held = true;
            // A deferral waits after every injection of the call, right before the call ends: its action, its
            // replacement or its injected failure.
            List<int> deferrals = [];

            // Let the other members of the group go first, releasing the gate so that they can. Outside a gather, and
            // in one whose other members have all finished, the call keeps the gate, so that a spawned task cannot go
            // first either (R-GATHER-2, #106). The deferral is applied when any event but a note or an outage transition was
            // recorded while it waited: a mark or an event of another call, an unknown effect included. Notes never
            // count, so observing cannot change exposure; a transition counts through the mark or call that caused it.
            async Task HoldAsync()
            {
                if (deferrals.Count == 0 || membership is not { } later || later.Group.Alone(later.Index)) return;
                // Count from before the release: a waiter on the gate may record its call at once.
                int start;
                lock (events) start = events.Count;
                gate.Release();
                held = false;
                try
                {
                    await later.Group.WaitAsync(later.Index, Group.State.Deferred, effective).ConfigureAwait(false);
                    await gate.WaitAsync(effective).ConfigureAwait(false);
                    held = true;
                }
                finally
                {
                    // A cancelled request ends its call here, as the deferral has held it so far (#48).
                    lock (events)
                        if (events.Skip(start).Any(e => e.Kind is not ("note" or "outage" or "release")))
                            foreach (int deferral in deferrals) Exposed(deferral, "applied");
                }
                EnsureActive();
                effective.ThrowIfCancellationRequested();
            }

            // A delay at a call of a gather member in a definition with domains: the call sleeps on the arm's clock,
            // releasing the gate so that the other members can run until it wakes (ADR 0065).
            async Task ParkAsync(Membership sleeper, (int Time, int Order) wakeup)
            {
                gate.Release();
                held = false;
                await sleeper.Group.WaitAsync(sleeper.Index, Group.State.Sleeping, effective, wakeup).ConfigureAwait(false);
                await gate.WaitAsync(effective).ConfigureAwait(false);
                held = true;
                lock (events) EnsureActive();
            }

            int admitted = 0;
            try
            {
                bool waiting;
                lock (events) waiting = holding.Count > 0;
                if (waiting)
                {
                    lock (events)
                    {
                        EnsureActive();
                        if (schedule.Calls == experiment.MaxCalls || events.Count > 2028)
                        {
                            capped = true;
                            Stop();
                        }
                    }
                    // The late requests due at this call complete before it, and before the outage transitions of its
                    // window.
                    await DueAsync(effective).ConfigureAwait(false);
                    lock (events)
                        if (events.Count > 2028)
                        {
                            capped = true;
                            Stop();
                        }
                }
                var (eligible, call, attempt, struck) = Enter(operation, agent, membership is { Group.Size: > 1 }, offers);
                executing.Value = attempt;
                lock (events) runningCalls.Add(attempt);
                admitted = attempt;
                if (struck) throw Signal("outage");
                // Whether a cancelled request would leave the call owing an injection (#48).
                bool owed = false;
                // The redeliver injection whose action runs twice (ADR 0066).
                int? again = null;
                try
                {
                    for (int position = 0; position < eligible.Count; position++)
                    {
                        int index = eligible[position];
                        var fault = experiment.Faults[index];
                        if (fault.Kind == "response_loss") continue;
                        bool later = eligible.Skip(position + 1).Any(i => experiment.Faults[i].Kind != "response_loss");
                        // A delay at a call of a gather member in a definition with domains puts the call to sleep on
                        // the arm's clock (ADR 0065).
                        var sleeper = fault.Kind == "delay" && experiment.Timed && call.Concurrent ? membership : null;
                        (int Time, int Order)? wakeup = null;
                        int injection;
                        lock (events)
                        {
                            injection = Apply(index, agent, attempt);
                            // A delay advances the clock with its injection, so nothing is recorded between them. One
                            // that puts its call to sleep registers the wake-up instead, past the limit stopping the arm
                            // while the call holds the gate.
                            if (sleeper is not null) wakeup = Wakeup(fault.Ms!.Value);
                            else if (fault.Kind == "delay") Advance(fault.Ms!.Value);
                        }
                        switch (fault.Kind)
                        {
                            case "defer":
                                deferrals.Add(injection);
                                break;
                            case "delay":
                                owed = later;
                                if (sleeper is not null && wakeup is { } at) await ParkAsync(sleeper, at).ConfigureAwait(false);
                                else if (experiment.Timed) await Task.Yield();
                                else await Task.Delay(fault.Ms!.Value, effective).ConfigureAwait(false);
                                break;
                            case "replace":
                                owed = true;
                                await HoldAsync().ConfigureAwait(false);
                                effective.ThrowIfCancellationRequested();
                                try
                                {
                                    return replace!(fault.Value!);
                                }
                                catch (UnchangedException) when (experiment.ApiVersion == Experiment.V3) { }
                                catch (UnchangedException)
                                {
                                    throw Fail(new InvalidOperationException(
                                        $"Unchanged needs apiVersion {Experiment.V3}."));
                                }
                                catch (Exception error)
                                {
                                    Fail(error, authored: false);
                                    throw;
                                }
                                // The replacement changed nothing: the call goes on to its later rules and its read, and
                                // its deferrals have waited (ADR 0073).
                                Resume(injection);
                                Exposed(injection, "ineffective");
                                deferrals.Clear();
                                break;
                            case "timeout" or "fail":
                                owed = true;
                                await HoldAsync().ConfigureAwait(false);
                                effective.ThrowIfCancellationRequested();
                                throw Signal(fault.Kind);
                            case "late":
                                // The request goes on without the agent: the engine keeps the action, and the agent
                                // sees a timeout.
                                owed = true;
                                lock (events)
                                {
                                    holding.Add(new Late(attempt, index + 1, operation, agent, async ct =>
                                    {
                                        var receipt = await invoke(ct).ConfigureAwait(false);
                                        return (receipt.IsUnknown, receipt.Committed);
                                    }, fault.Calls, fault.Ms is { } wait ? schedule.Clock + wait : null, injection));
                                    // A gather delay can put an earlier call's injection last.
                                    if (holding.Count > 1 && holding[^2].Call > attempt)
                                        holding.Sort((a, b) => a.Call.CompareTo(b.Call));
                                }
                                await HoldAsync().ConfigureAwait(false);
                                effective.ThrowIfCancellationRequested();
                                throw Signal("timeout");
                            case "redeliver":
                                // The action runs twice once the call's other effects have acted (ADR 0066).
                                again = injection;
                                break;
                            default:
                                var context = new FaultContext(fault, Number, index + 1, schedule.Calls, agent)
                                {
                                    Attempt = attempt
                                };
                                FaultEffect effect;
                                owed = true;
                                try
                                {
                                    effect = await handlers[fault.Kind](context, effective).ConfigureAwait(false);
                                }
                                catch (OperationCanceledException) when (effective.IsCancellationRequested) { throw; }
                                catch (Exception error)
                                {
                                    Fail(error, authored: false);
                                    throw;
                                }
                                if (effect == FaultEffect.Fail)
                                {
                                    Exposed(injection, "applied");
                                    await HoldAsync().ConfigureAwait(false);
                                    effective.ThrowIfCancellationRequested();
                                    throw Signal(fault.Kind);
                                }
                                if (effect != FaultEffect.Continue)
                                    throw Fail(new InvalidOperationException(
                                        $"The handler for '{fault.Kind}' must return FaultEffect.Continue or FaultEffect.Fail."));
                                Resume(injection);
                                lock (events) open[(attempt, index + 1)] = injection;
                                break;
                        }
                        EnsureActive();
                        effective.ThrowIfCancellationRequested();
                    }
                    owed = false;
                    await HoldAsync().ConfigureAwait(false);
                    effective.ThrowIfCancellationRequested();
                }
                catch (OperationCanceledException) when (owed)
                {
                    Interrupt();
                    throw;
                }
                var receipt = await invoke(effective).ConfigureAwait(false);
                // A v1 record cannot say what a failed write did.
                if (receipt.Error is { } failure && experiment.ApiVersion != Experiment.V3)
                    ExceptionDispatchInfo.Throw(failure);
                if (receipt is { IsUnknown: true, Committed: true })
                    throw Fail(new InvalidOperationException(
                        $"The receipt of write '{operation}' cannot be both committed and unknown."));
                // Both deliveries run before either is recorded (ADR 0066).
                var copy = again is int redelivery
                    ? await RedeliverAsync(operation, invoke, redelivery, effective).ConfigureAwait(false)
                    : null;
                if (receipt.IsUnknown && experiment.ApiVersion != Experiment.V3)
                    throw Fail(new InvalidOperationException(
                        $"Receipt.Unknown for write '{operation}' needs apiVersion {Experiment.V3}."));
                lock (events)
                {
                    Delivered(operation, agent, attempt, receipt.IsUnknown, receipt.Committed, call);
                    if (copy is { } second) Delivered(operation, agent, attempt, second.IsUnknown, second.Committed, call);
                    // The reply is lost after the last delivery when one committed.
                    if (call.Committed && schedule.Lost(eligible) is int index)
                    {
                        Apply(index, agent, attempt);
                        throw Signal("response_loss");
                    }
                }
                if (receipt.Error is { } thrown) ExceptionDispatchInfo.Throw(thrown);
                return receipt.Value;
            }
            finally
            {
                lock (events) runningCalls.Remove(admitted);
                executing.Value = 0;
                if (held) gate.Release();
            }
        }
        finally
        {
            if (membership is { } done) done.Group.End(done.Index);
        }
    }

    // Deliver a write's request a second time, right after the first (ADR 0066). The redelivery is applied once its
    // action runs. The agent gets the first result, so the second's exception, or its error, is dropped; its receipt,
    // if any, is what it did.
    private async Task<(bool IsUnknown, bool Committed)?> RedeliverAsync<T>(string operation,
        Func<CancellationToken, Task<Receipt<T>>> invoke, int injection, CancellationToken cancellationToken)
    {
        Exposed(injection, "applied");
        Receipt<T> copy;
        try
        {
            copy = await invoke(cancellationToken).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { throw; }
        catch (Exception)
        {
            lock (events) EnsureActive();
            return null;
        }
        lock (events) EnsureActive();
        if (copy is { IsUnknown: true, Committed: true })
            throw Fail(new InvalidOperationException(
                $"The receipt of write '{operation}' cannot be both committed and unknown, each time it is delivered."));
        return (copy.IsUnknown, copy.Committed);
    }

    // Record what one delivery of a write did.
    private void Delivered(string operation, string agent, int attempt, bool unknown, bool committed, CallFacts call)
    {
        lock (events)
            if (unknown) Record("unknown", operation, agent, call: attempt);
            else if (committed)
            {
                Record("commit", operation, agent, call: attempt);
                call.Committed = true;
            }
    }

    private (List<int> Eligible, CallFacts Call, int Attempt, bool Struck) Enter(string operation, string agent,
        bool concurrent, IReadOnlySet<string>? offers)
    {
        lock (events)
        {
            EnsureActive();
            if (schedule.Calls == experiment.MaxCalls || events.Count > 2028)
            {
                capped = true;
                Stop();
            }
            Transitions(schedule.Entering());
            Record("call", operation, agent, gather: concurrent);
            int attempt = events.Count;
            var call = new CallFacts(concurrent, (offers ?? FrozenSet<string>.Empty).Where(handlers.ContainsKey)
                .ToFrozenSet(StringComparer.Ordinal));
            facts[attempt] = call;
            var eligible = schedule.Enter(operation, agent);
            // A call into a domain that is down fails before any rule acts, and before a mark on another thread could
            // end the outage.
            if (schedule.Covering(operation) is not int down) return (eligible, call, attempt, false);
            Apply(down, agent, attempt);
            Transitions(schedule.Struck(down));
            return (eligible, call, attempt, true);
        }
    }

    // Records an injection and returns its index in the trace. A custom effect ends the call unless its handler
    // returns Continue, which Resume then records. A deferral changes nothing until another call goes first, a late
    // request until it completes and a redelivery until the second delivery runs; a custom effect is unknown until it
    // fails or an adapter reports.
    private int Apply(int index, string agent, int attempt)
    {
        schedule.Applications[index]++;
        string kind = experiment.Faults[index].Kind;
        string exposure = kind switch
        {
            "defer" or "late" or "redeliver" => "ineffective",
            "delay" or "replace" or "timeout" or "fail" or "response_loss" or "outage" => "applied",
            _ => "unknown"
        };
        lock (events)
        {
            Record("inject", kind, agent, index + 1, attempt, kind is not ("delay" or "defer" or "redeliver"), exposure);
            return events.Count - 1;
        }
    }

    private void Resume(int injection)
    {
        lock (events)
            if (schedule.AtCommit) events[injection] = events[injection] with { Stop = false };
    }

    private void Record(string kind, string name, string agent, int rule = 0, int call = 0, bool? stop = null,
        string? exposure = null, bool gather = false)
    {
        lock (events)
        {
            if (events.Count == 2048) Stop();
            TraceEvent e = schedule.AtCommit && kind is "inject" or "commit" or "unknown" or "complete"
                ? new(events.Count + 1, kind, name, agent, rule)
                {
                    Call = call,
                    Stop = kind == "inject" ? stop : null,
                    Exposure = kind == "inject" ? exposure : null
                }
                : schedule.AtCommit && gather
                ? new(events.Count + 1, kind, name, agent, rule) { Gather = true }
                : new(events.Count + 1, kind, name, agent, rule);
            events.Add(experiment.Timed ? e with { Time = schedule.Clock } : e);
        }
    }

    internal void Capture(Action<int> capture)
    {
        lock (events)
        {
            EnsureActive();
            try { capture(events.Count); }
            catch (FormatException error) { throw Fail(error); }
        }
    }

    internal void EnsureActive()
    {
        token.ThrowIfCancellationRequested();
        if (completed) throw Fail(new InvalidOperationException("Trial has ended."));
        if (stopped || Environment.GetEnvironmentVariable("PERTURB_STOP") == "1" || stop?.Invoke() == true) Stop();
        if (interrupted) throw Fail(new InvalidOperationException("A cancelled request ended the arm; it records no more work."));
    }

    // A request was cancelled while its call still owed an injection: a selected rule not yet recorded, a custom
    // handler that had not answered, or a failure or replacement that a deferral held (#48). The record cannot show
    // what the call did, so the arm ends as Infrastructure Error and records no more work. A cancellation of the arm
    // itself, by its stop, deadline or caller or when it ends, is not one.
    private void Interrupt(string message = "A request was cancelled before its call recorded its selected injections.")
    {
        lock (events)
        {
            if (completed || cancellation.IsCancellationRequested) return;
            interrupted = true;
            Fail(new InvalidOperationException(message));
        }
    }

    // A write request that a late injection ended (ADR 0064): the engine keeps its action and runs it once, after
    // Remaining later calls of the arm, once the virtual clock reaches Due, or when the host settles.
    private sealed class Late(int call, int rule, string name, string agent,
        Func<CancellationToken, Task<(bool Unknown, bool Committed)>> action, int? remaining, int? due, int injection)
    {
        public int Call { get; } = call;
        public int Rule { get; } = rule;
        public string Name { get; } = name;
        public string Agent { get; } = agent;
        public Func<CancellationToken, Task<(bool Unknown, bool Committed)>> Action { get; } = action;
        public int? Remaining { get; set; } = remaining;
        public int? Due { get; } = due;
        public int Injection { get; } = injection;
    }

    // Before a call is admitted: count it for every held late request and complete those it makes due, in the order
    // their calls were admitted. A request timed by ms is due once the clock has reached its time.
    private async Task DueAsync(CancellationToken cancellationToken)
    {
        List<Late> due = [];
        lock (events)
        {
            int clock = schedule.Clock;
            foreach (var item in holding)
            {
                if (item.Remaining is { } remaining)
                {
                    item.Remaining = remaining - 1;
                    if (remaining == 1) due.Add(item);
                }
                else if (item.Due is { } time && time <= clock) due.Add(item);
            }
        }
        foreach (var item in due)
        {
            lock (events) holding.Remove(item);
            await LandAsync(item, cancellationToken).ConfigureAwait(false);
        }
    }

    // Run a held request once, under the operation gate, as the call it belongs to, and record what it did. Its
    // injection is then applied. Its reply and its error reach nobody: the agent saw a timeout long ago.
    private async Task LandAsync(Late item, CancellationToken cancellationToken)
    {
        lock (events)
        {
            Record("complete", item.Name, item.Agent, item.Rule, item.Call);
            Exposed(item.Injection, "applied");
            runningCalls.Add(item.Call);
        }
        int outer = executing.Value;
        executing.Value = item.Call;
        try
        {
            (bool Unknown, bool Committed) receipt;
            try
            {
                receipt = await item.Action(cancellationToken).ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                // The record cannot show what the request did.
                Interrupt("A request was cancelled while a late request completed.");
                throw;
            }
            catch (Exception error) when (error is not ExperimentStoppedException)
            {
                // Nobody can receive the error, so the record could not show what the request did: a host defect.
                Fail(error, authored: false);
                throw;
            }
            if (receipt is { Unknown: true, Committed: true })
                throw Fail(new InvalidOperationException(
                    $"The receipt of write '{item.Name}' cannot be both committed and unknown."));
            lock (events)
            {
                if (receipt.Unknown) Record("unknown", item.Name, item.Agent, call: item.Call);
                else if (receipt.Committed)
                {
                    Record("commit", item.Name, item.Agent, call: item.Call);
                    facts[item.Call].Committed = true;
                }
            }
        }
        finally
        {
            lock (events) runningCalls.Remove(item.Call);
            executing.Value = outer;
        }
    }

    /// <summary>
    /// Complete every request that a <c>late</c> injection still holds, in the order their calls were admitted
    /// (<see cref="Experiment.V3"/>, ADR 0064). Call it when the agent has finished and before measuring: a request that
    /// never completes leaves its injection ineffective, so the arm is Not Exercised. It does nothing when nothing is
    /// held. Calling it inside an operation, or while a forked task or a gather member can run, is a host defect: the
    /// arm ends as Infrastructure Error.
    /// </summary>
    public async Task SettleAsync()
    {
        lock (events) EnsureActive();
        bool running;
        lock (events) running = children.Any(t => !t.IsCompleted) || memberTasks.Any(t => !t.IsCompleted);
        if (executing.Value != 0 || member.Value is not null || forked.Value || running)
            throw Fail(new InvalidOperationException(
                "Settle outside an operation, when no spawned task or gather member can run."));
        await gate.WaitAsync(cancellation).ConfigureAwait(false);
        try
        {
            while (true)
            {
                Late item;
                lock (events)
                {
                    if (holding.Count == 0) break;
                    item = holding[0];
                    holding.RemoveAt(0);
                }
                await LandAsync(item, cancellation).ConfigureAwait(false);
            }
        }
        finally
        {
            gate.Release();
        }
    }

    internal async Task CompleteAsync(bool unhandledInjected = false)
    {
        Task[] pendingChildren;
        Task[] pendingMembers;
        lock (events)
        {
            completed = true;
            pendingChildren = children.ToArray();
            pendingMembers = memberTasks.Where(t => !t.IsCompleted).ToArray();
        }
        bool unjoinedChild = pendingChildren.Any(t => !t.IsCompleted);
        bool unjoinedMember = pendingMembers.Length > 0;
        if (unjoinedChild || unjoinedMember)
        {
            try { Runner.Observe(source.CancelAsync()); }
            catch (ObjectDisposedException) { }
        }
        if (pendingChildren.Length > 0 || unjoinedMember)
        {
            try { await Task.WhenAll([.. pendingChildren, .. pendingMembers]).ConfigureAwait(false); }
            catch (Exception) { }
            lock (events)
            {
                token.ThrowIfCancellationRequested();
                // An abort takes precedence over the child failures it causes.
                if (stopped) Stop();
                if (!unhandledInjected)
                {
                    if (unjoinedMember)
                        throw new InvalidOperationException("Await GatherAsync before returning.");
                    bool failed = pendingChildren.Any(t =>
                        t.IsCanceled || (t.IsFaulted && t.Exception!.InnerExceptions.Any(e => !Escaped(e))));
                    if (unjoinedChild || failed)
                        throw new InvalidOperationException("Await successful trial children before returning.");
                }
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
                if (!unhandledInjected && outstanding) throw new InvalidOperationException("Scenario did not await its operations.");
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
            deadlineExpired = true;
            completed = true;
            pending = [execution, .. children, .. memberTasks];
        }
        Task cancelling;
        try { cancelling = source.CancelAsync(); }
        catch (ObjectDisposedException) { cancelling = Task.CompletedTask; }
        var all = Task.WhenAll([cancelling, .. pending]);
        try { await all.WaitAsync(TimeSpan.FromSeconds(1)).ConfigureAwait(false); }
        catch (Exception) { Runner.Observe(all); }
        lock (events) final = events.ToArray();
    }

    internal IReadOnlyList<TraceEvent> Events => final is { } snapshot ? Array.AsReadOnly(snapshot) : events.AsReadOnly();

    internal IReadOnlyDictionary<int, CallFacts> Facts
    {
        get { lock (events) return new Dictionary<int, CallFacts>(facts); }
    }
}
