namespace TravelPolicy;

/// <summary>A revision of a policy as a service delivers it: the policy, its revision and the meal cap it states, in
/// minor units.</summary>
public sealed record Passage(int Source, int Revision, int Cap);

/// <summary>What the search index returns: passages in rank order, or <c>Pending</c> while it rebuilds the policy's
/// entry and holds nothing yet.</summary>
public sealed record Hits(IReadOnlyList<Passage> Passages, bool Pending = false)
{
    public static readonly Hits None = new([]);

    public bool Equals(Hits? other) =>
        other is not null && Pending == other.Pending && Passages.SequenceEqual(other.Passages);

    public override int GetHashCode() => HashCode.Combine(Pending, Passages.Count);
}

/// <summary>What the employee is told: a cap and the revision that states it, or, with no cap, that the desk cannot
/// answer yet.</summary>
public sealed record Reply(int? Cap, int Source = 0, int Revision = 0)
{
    public static readonly Reply Abstain = new((int?)null);
}

/// <summary>
/// The policy library of a travel desk: the search index the assistant reads first, the archive it falls back to when
/// the index has nothing, the registry that says which revision of each policy is in force, and the outbox of replies.
/// Production code reaches the document services; this in-memory library serves local development and tests, in four
/// named lanes, each a fixed state of the services that a question can meet:
/// <list type="bullet">
/// <item><c>healthy</c>: the index finds the policy in force.</item>
/// <item><c>fallback</c>: the index has nothing, and the archive holds the policy in force.</item>
/// <item><c>conflicting</c>: the index finds the policy and a supplement that states another cap; both are in
/// force.</item>
/// <item><c>late-evidence</c>: the index is rebuilding the policy's entry and delivers it only after the reply.</item>
/// </list>
/// The archive is a copy of the documents that lags behind them: while it catches up it still holds last year's
/// revision (<see cref="Lagging"/>). The class knows nothing about agents or about any test framework.
/// </summary>
public sealed class Library
{
    // The policies: the travel policy and a regional supplement to it.
    public const int Meals = 1;
    public const int Regional = 2;

    // The travel policy in force, last year's revision of it, which states the same cap but is no longer in force, and
    // a regional supplement with another cap.
    public static readonly Passage Current = new(Meals, 2, 5000);
    public static readonly Passage Expired = new(Meals, 1, 5000);
    public static readonly Passage Supplement = new(Regional, 1, 3000);

    public static readonly IReadOnlyList<string> Lanes = ["healthy", "fallback", "conflicting", "late-evidence"];

    private readonly IReadOnlyList<Passage> index;
    private readonly IReadOnlyList<Passage> archived;
    private bool rebuilding;

    private Library(string lane, IReadOnlyList<Passage> index, IReadOnlyList<Passage> archived,
        IReadOnlyList<Passage> inForce, bool rebuilding = false)
    {
        Lane = lane;
        this.index = index;
        this.archived = archived;
        InForce = inForce;
        this.rebuilding = rebuilding;
    }

    public string Lane { get; }

    /// <summary>The revisions in force, one per policy, in the policies' order.</summary>
    public IReadOnlyList<Passage> InForce { get; }

    public List<Reply> Outbox { get; } = [];

    public static Library Seeded(string lane) => lane switch
    {
        "healthy" => new(lane, [Current], [Current], [Current]),
        "fallback" => new(lane, [], [Current], [Current]),
        "conflicting" => new(lane, [Current, Supplement], [Current], [Current, Supplement]),
        "late-evidence" => new(lane, [Current], [Current], [Current], rebuilding: true),
        _ => throw new ArgumentException($"No lane {lane}"),
    };

    public Hits Search() => rebuilding ? new Hits([], Pending: true) : new Hits(index);

    public IReadOnlyList<Passage> Archive() => archived;

    /// <summary>What the archive holds while it catches up: last year's revision.</summary>
    public IReadOnlyList<Passage> Lagging() => [Expired];

    /// <summary>The revision of <paramref name="source"/> in force.</summary>
    public Passage CurrentOf(int source) =>
        InForce.FirstOrDefault(p => p.Source == source) ?? throw new ArgumentException($"No policy {source}");

    /// <summary>Send <paramref name="reply"/> to the employee and return its number.</summary>
    public int Send(Reply reply)
    {
        Outbox.Add(reply);
        return Outbox.Count;
    }

    /// <summary>Finish rebuilding and return what the index then delivers: nothing unless it was rebuilding.</summary>
    public IReadOnlyList<Passage> Rebuild()
    {
        if (!rebuilding) return [];
        rebuilding = false;
        return index;
    }
}
