namespace Perturb;

/// <summary>
/// An arm's virtual clock, in milliseconds from the start of the arm (ADR 0030). Waiting on it advances it at once
/// instead of waiting in real time, so a five-minute outage fits in a test. A definition that declares domains records
/// its time on every event; a <c>delay</c> advances it too, and with domains it does not wait in real time either.
/// The arm deadline stays on the real clock, and the virtual clock is never a latency.
/// </summary>
public sealed class VirtualClock
{
    private readonly Trial trial;

    internal VirtualClock(Trial trial) => this.trial = trial;

    /// <summary>The virtual milliseconds since the arm started.</summary>
    public int Now => trial.Now;

    /// <summary>
    /// Advance the clock by <paramref name="milliseconds"/> (0 to 86,400,000), ending each outage whose time is up on
    /// the way. Waiting outside an operation from a gather member or a forked task, or while one can run, is a host
    /// defect: the arm ends as Infrastructure Error. A wait past 86,400,000 ms stops the arm.
    /// </summary>
    public Task SleepAsync(int milliseconds, CancellationToken cancellationToken = default) =>
        trial.SleepAsync(milliseconds, cancellationToken);
}
