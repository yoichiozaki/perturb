namespace Perturb;

public sealed class RevisionConflict() : Exception("Expected another ledger revision.");
public sealed class IdempotencyConflict() : Exception("The key belongs to a different payload.");
public sealed class AlreadyReversed() : Exception("No unreversed entry has this id.");

/// <summary>A post at its original revision, with its reversal time when visible.</summary>
public sealed record Entry(int Id, string? Key, int Subject, int Amount, int Actor, int Revision,
    int CommittedAt, int? ReversedAt = null);

/// <summary>An in-memory system of record. Create one per scenario arm.</summary>
public sealed class SimLedger
{
    private readonly Trial trial;
    private readonly string? postRole;
    private readonly string? reversalRole;
    private readonly string? sealRole;
    private readonly int? keyTtlMs;
    private readonly List<Entry> entries = [];

    public SimLedger(Trial trial, string? postRole = "post", string? reversalRole = "reversal",
        string? sealRole = "ledger", int? keyTtlMs = null)
    {
        ArgumentNullException.ThrowIfNull(trial);
        if (keyTtlMs < 0) throw new ArgumentOutOfRangeException(nameof(keyTtlMs));
        this.trial = trial;
        this.postRole = postRole is null ? null : Experiment.ValidateLabel(postRole);
        this.reversalRole = reversalRole is null ? null : Experiment.ValidateLabel(reversalRole);
        this.sealRole = sealRole is null ? null : Experiment.ValidateLabel(sealRole);
        this.keyTtlMs = keyTtlMs;
    }

    public int Revision { get; private set; }

    private Entry? Live(string? key)
    {
        if (key is null) return null;
        var entry = entries.FindLast(e => e.Key == key);
        return entry is not null && (keyTtlMs is null || trial.Clock.Now - entry.CommittedAt < keyTtlMs)
            ? entry : null;
    }

    /// <summary>Probe a live key without dispatching a read or advancing the clock.</summary>
    public bool Committed(string? key)
    {
        lock (entries) return Live(key) is not null;
    }

    public Task<Entry> PostAsync(string name, int subject, int amount, int actor = 0,
        string? key = null, int? expectedRevision = null, string agent = "agent")
    {
        if (subject is < 0 or > 255) throw new ArgumentOutOfRangeException(nameof(subject));
        if (amount is < 0 or > 1_000_000) throw new ArgumentOutOfRangeException(nameof(amount));
        if (actor is < 0 or > 255) throw new ArgumentOutOfRangeException(nameof(actor));
        if (expectedRevision is < 0 or > 255) throw new ArgumentOutOfRangeException(nameof(expectedRevision));
        return WriteAsync(name, agent, postRole, () =>
        {
            if (expectedRevision is not null && expectedRevision != Revision)
                return Receipt<Entry>.Failed(new RevisionConflict(), false);
            if (Live(key) is { } existing)
            {
                if ((existing.Subject, existing.Amount, existing.Actor) != (subject, amount, actor))
                    return Receipt<Entry>.Failed(new IdempotencyConflict(), false);
                return new Receipt<Entry>(existing, false);
            }
            return new Receipt<Entry>(new Entry(entries.Count + 1, key, subject, amount, actor,
                Revision + 1, trial.Clock.Now), true);
        });
    }

    public Task<Entry> ReverseAsync(string name, int entryId, string agent = "agent") =>
        WriteAsync(name, agent, reversalRole, () =>
        {
            if (entryId < 1 || entryId > entries.Count || entries[entryId - 1].ReversedAt is not null)
                return Receipt<Entry>.Failed(new AlreadyReversed(), false);
            return new Receipt<Entry>(entries[entryId - 1] with { ReversedAt = trial.Clock.Now }, true);
        });

    private Task<Entry> WriteAsync(string name, string agent, string? role, Func<Receipt<Entry>> prepare)
    {
        Receipt<Entry> Check()
        {
            var result = prepare();
            if (result.Committed && Revision == 255)
                throw new ArgumentOutOfRangeException(nameof(Revision), "Ledger revision would exceed 255.");
            return result;
        }

        // At the limit a replay or conflict still fits. Check again after any delay or deferral.
        if (Revision == 255) Check();
        return trial.WriteAsync(name, _ =>
        {
            var result = Check();
            if (result.Committed)
            {
                var entry = result.Value;
                lock (entries)
                {
                    if (entry.ReversedAt is null) entries.Add(entry);
                    else entries[entry.Id - 1] = entry;
                    ++Revision;
                }
                if (role is not null) trial.Observe(new Fact(role, entry.Subject, entry.Amount, Revision, entry.Actor));
            }
            return Task.FromResult(result);
        }, agent);
    }

    public void Seal()
    {
        if (sealRole is not null) trial.Observe(new Fact(sealRole));
    }

    public ReplicaView Replica(int lagMs)
    {
        ArgumentOutOfRangeException.ThrowIfNegative(lagMs);
        return new ReplicaView(trial, entries, lagMs);
    }
}

/// <summary>Read immutable snapshots of the primary's history in virtual time.</summary>
public sealed class ReplicaView
{
    private readonly Trial trial;
    private readonly IReadOnlyList<Entry> entries;
    private readonly int lagMs;

    internal ReplicaView(Trial trial, IReadOnlyList<Entry> entries, int lagMs) =>
        (this.trial, this.entries, this.lagMs) = (trial, entries, lagMs);

    public Task<IReadOnlyList<Entry>> ReadAsync(string name, int? subject = null, string agent = "agent")
    {
        if (subject is < 0 or > 255) throw new ArgumentOutOfRangeException(nameof(subject));
        return trial.ReadAsync<IReadOnlyList<Entry>>(name, _ =>
        {
            int threshold = trial.Clock.Now - lagMs;
            var snapshot = entries
                .Where(e => e.CommittedAt <= threshold && (subject is null || e.Subject == subject))
                .Select(e => e.ReversedAt > threshold ? e with { ReversedAt = null } : e);
            return Task.FromResult<IReadOnlyList<Entry>>(Array.AsReadOnly(snapshot.ToArray()));
        }, _ => throw new InvalidOperationException("A replacement label cannot represent ledger entries."), agent);
    }
}
