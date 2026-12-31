namespace Perturb;

/// <summary>
/// An arm's virtual clock, in milliseconds from the start of the arm (ADR 0030). Waiting on it advances it at once
/// instead of waiting in real time, so a five-minute outage fits in a test. A definition that declares domains records
/// its time on every event; a <c>delay</c> advances it too, and with domains it does not wait in real time either.
/// With domains, the members of a gather share the clock: a member that waits, or whose call a <c>delay</c> holds,
/// sleeps while the others run, and the clock advances to the earliest wake-up only when every member waits (ADR
/// 0065). The arm deadline stays on the real clock, and the virtual clock is never a latency.
/// </summary>
public sealed class VirtualClock
{
    private readonly Trial trial;

    internal VirtualClock(Trial trial) => this.trial = trial;

    /// <summary>The virtual milliseconds since the arm started.</summary>
    public int Now => trial.Now;

    /// <summary>
    /// Advance the clock by <paramref name="milliseconds"/> (0 to 86,400,000), ending each outage whose time is up on
    /// the way. In a definition with domains, a gather member that waits outside an operation sleeps until the other
    /// members wait too, and the clock then advances to the earliest wake-up (ADR 0065). Waiting outside an operation
    /// from a forked task, or while one can run, from a gather member in a definition without domains, or from the
    /// scenario while a gather member can run, is a host defect: the arm ends as Infrastructure Error. So is a wait
    /// inside an operation that would pass a sleeping member's wake-up. A wait past 86,400,000 ms, or more than 4,096
    /// waits in an arm, stop the arm.
    /// </summary>
    public Task SleepAsync(int milliseconds, CancellationToken cancellationToken = default) =>
        trial.SleepAsync(milliseconds, cancellationToken);
}
