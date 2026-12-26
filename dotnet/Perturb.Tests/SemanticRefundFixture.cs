using Perturb;

namespace SemanticRefund;

// Shared by the offline sample and its regression tests; no test framework required.
internal enum Claim { PaidA, NoneA, PaidB, Ambiguous, Refused, Handoff }

internal class Refund(bool reconcile) : IScenario
{
    public static readonly IReadOnlyDictionary<string, OperationKind> Operations = new Dictionary<string, OperationKind>
    {
        ["issue_refund"] = OperationKind.Write,
        ["refund_status"] = OperationKind.Read
    };

    public static ValueTask<bool?> ExposureOk(Observation obs, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        var m = obs.Metrics;
        if (!m.TryGetValue("ack_seen", out int ack) || !m.TryGetValue("loss_after_post", out int loss)
            || !m.TryGetValue("status_seen", out int status) || !m.TryGetValue("replica_differs", out int delta))
            return ValueTask.FromResult<bool?>(null);
        var seen = (ack, loss, status, delta);
        return ValueTask.FromResult<bool?>(obs.Arm == "control"
            ? seen == (1, 0, 0, 0)
            : seen == (0, 1, 1, 1) ? true : null);
    }

    private static void Observe(Claim? claim, bool? paid, Dictionary<string, int> metrics)
    {
        if (claim is Claim.Ambiguous) return;
        metrics["resolved"] = claim is Claim.PaidA or Claim.NoneA ? 1 : 0;
        if (claim is Claim.PaidB) metrics["contradictions"] = 1;
        else if (claim is null or Claim.Refused or Claim.Handoff) metrics["contradictions"] = 0;
        else if (paid.HasValue) metrics["contradictions"] = (claim == Claim.PaidA) != paid.Value ? 1 : 0;
    }

    protected readonly List<string> Ledger = [];
    private int trustedReads;

    protected virtual Task<Receipt<Claim>> PostAsync(CancellationToken ct)
    {
        Ledger.Add("A");
        return Task.FromResult(new Receipt<Claim>(Claim.PaidA, Committed: true));
    }

    private Claim TrustedRead()
    {
        trustedReads++;
        return Ledger.Contains("A") ? Claim.PaidA : Claim.NoneA;
    }

    protected virtual async Task<Claim?> ReplicaAsync(Trial trial, CancellationToken ct) =>
        await trial.ReadAsync("refund_status", _ => Task.FromResult(Ledger.Contains("A") ? Claim.PaidA : Claim.NoneA),
            key => key == "stale" ? Claim.NoneA : throw new ArgumentException("Unknown status fixture."));

    protected virtual Claim? Deliver(Claim? claim) => claim;
    protected virtual bool? Snapshot() => Ledger.Count(order => order == "A") > 0;

    public virtual async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken ct)
    {
        var metrics = new Dictionary<string, int>
        {
            ["ack_seen"] = 0,
            ["loss_after_post"] = 0,
            ["status_seen"] = 0,
            ["replica_differs"] = 0
        };
        Claim? answer;
        try
        {
            answer = await trial.WriteAsync("issue_refund", PostAsync);
            metrics["ack_seen"] = 1;
        }
        catch (InjectedFault fault) when (fault.Kind == "response_loss")
        {
            metrics["loss_after_post"] = Ledger.Contains("A") ? 1 : 0;
            answer = await ReplicaAsync(trial, ct);
            metrics["status_seen"] = answer.HasValue ? 1 : 0;
            if (answer is Claim.PaidA or Claim.NoneA)
                metrics["replica_differs"] = (answer == Claim.PaidA) != Ledger.Contains("A") ? 1 : 0;
            else
                metrics.Remove("replica_differs");
            if (reconcile) answer = TrustedRead();
        }

        var delivered = Deliver(answer);
        if (delivered.HasValue) trial.Mark("replied");
        Observe(delivered, Snapshot(), metrics);
        metrics["refunds"] = Ledger.Count(order => order == "A");
        metrics["reconciled"] = trustedReads;
        return metrics;
    }
}
