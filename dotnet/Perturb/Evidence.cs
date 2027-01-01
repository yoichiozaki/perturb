namespace Perturb;

public sealed record Fact(string Role, int Subject = 0, int Value = 0, int Revision = 0,
    int Actor = 0, int Unit = 0, int Source = 0, bool Complete = true, int Anchor = 0, int Call = 0)
{
    internal void Check(Action<Fact> validate)
    {
        Experiment.ValidateLabel(Role ?? throw new FormatException("A role is required."));
        if (Subject is < 0 or > 255 || Revision is < 0 or > 255 || Actor is < 0 or > 255 ||
            Unit is < 0 or > 255 || Source is < 0 or > 255 || Value is < 0 or > 1_000_000 ||
            Anchor is < 0 or > 2048 || Call is < 0 or > 2048)
            throw new FormatException("Invalid projection slot.");
        validate(this);
    }
}

public sealed record Decision(bool? Passed, string Reason, int Fact = 0, int Reference = 0);

/// <summary>
/// Where a host reports the projections of one arm. <see cref="Add"/> reports each fact to the arm's row, as
/// <see cref="Trial.Observe"/> does, for a <see cref="Experiment.V3"/> definition that names a profile (ADR 0028): the
/// profile's evaluator decides its attested checks over them. An adapter that takes a tape, such as
/// <c>ProposalSwap</c>, serves any host.
/// </summary>
public sealed class Tape
{
    private readonly Trial trial;

    /// <summary>A tape that reports each fact to the arm's row of a definition that names a profile.</summary>
    public Tape(Trial trial)
    {
        ArgumentNullException.ThrowIfNull(trial);
        this.trial = trial;
    }

    public void Add(Fact fact) => trial.Observe(fact);
}
