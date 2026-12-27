namespace Perturb;

public sealed record Fact(string Role, int Subject = 0, int Value = 0, int Revision = 0,
    int Actor = 0, int Unit = 0, int Source = 0, bool Complete = true, int Anchor = 0)
{
    internal void Check(Action<Fact> validate)
    {
        Experiment.ValidateLabel(Role ?? throw new FormatException("A role is required."));
        if (Subject is < 0 or > 255 || Revision is < 0 or > 255 || Actor is < 0 or > 255 ||
            Unit is < 0 or > 255 || Source is < 0 or > 255 || Value is < 0 or > 1_000_000 ||
            Anchor is < 0 or > 2048)
            throw new FormatException("Invalid projection slot.");
        validate(this);
    }
}

public sealed record Decision(bool? Passed, string Reason, int Fact = 0, int Reference = 0);

public sealed class Tape
{
    private readonly Trial trial;
    private readonly Action<Fact> validate;
    private readonly List<Fact> items = [];
    // A tape that reports each fact to the arm's row instead of keeping it (ADR 0028).
    private readonly bool observing;
    internal Tape(Trial trial, Action<Fact> validate) => (this.trial, this.validate) = (trial, validate);
    internal Tape(Trial trial) : this(trial, _ => { }) => observing = true;
    private bool sealedTape;

    internal IReadOnlyList<Fact> Snapshot()
    {
        trial.Capture(_ => sealedTape = true);
        return Array.AsReadOnly(items.ToArray());
    }

    public void Add(Fact fact)
    {
        if (observing)
        {
            trial.Observe(fact);
            return;
        }
        trial.Capture(anchor =>
        {
            if (sealedTape || fact is not { Anchor: 0 } || items.Count >= 64)
                throw new FormatException("Expected at most 64 unanchored facts per arm.");
            fact.Check(validate);
            items.Add(fact with { Anchor = anchor });
        });
    }
}
