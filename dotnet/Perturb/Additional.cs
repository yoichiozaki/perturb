namespace Perturb;

public sealed partial class ScenarioRegistry
{
    static partial void RegisterAdditional(ScenarioRegistry registry)
    {
        registry.Register("rag", new Dictionary<string, OperationKind>
        {
            ["search"] = OperationKind.Read,
            ["reason"] = OperationKind.Call
        }, variant => new KnowledgeScenario(variant == "fixed"));
        registry.Register("grounded-policy", new Dictionary<string, OperationKind>
        {
            ["search"] = OperationKind.Read
        }, variant => new GroundedPolicy(variant == "fixed"));
        registry.Register("finance", new Dictionary<string, OperationKind>
        {
            ["refresh"] = OperationKind.Read,
            ["transfer"] = OperationKind.Write,
            ["status"] = OperationKind.Read
        }, variant => new FinancialScenario(variant == "fixed"));
        registry.Register("team", new Dictionary<string, OperationKind>
        {
            ["delegate"] = OperationKind.Call,
            ["approval"] = OperationKind.Read,
            ["execute"] = OperationKind.Write
        }, variant => new TeamScenario(variant == "fixed"));
        registry.Register("cart", new Dictionary<string, OperationKind>
        {
            ["load"] = OperationKind.Read,
            ["save"] = OperationKind.Write
        }, variant => new CartScenario(variant == "fixed"));
        registry.Register("inflight", new Dictionary<string, OperationKind>
        {
            ["refund"] = OperationKind.Write,
            ["refund_status"] = OperationKind.Read
        }, variant => new InflightScenario(variant == "fixed"));
        registry.Register("inflight-retry", new Dictionary<string, OperationKind>
        {
            ["refund"] = OperationKind.Write,
            ["refund_status"] = OperationKind.Read
        }, variant => new InflightScenario(variant == "fixed", Retry: true));
        registry.Register("stock", new Dictionary<string, OperationKind>
        {
            ["stock"] = OperationKind.Read,
            ["hold"] = OperationKind.Write,
            ["release"] = OperationKind.Write
        }, variant => new StockScenario(variant == "fixed"));
        registry.Register("outage", new Dictionary<string, OperationKind>
        {
            ["issue_refund"] = OperationKind.Write,
            ["model"] = OperationKind.Call
        }, variant => new OutageScenario(variant == "fixed"));
        registry.Register("reconcile", new Dictionary<string, OperationKind>
        {
            ["issue_refund"] = OperationKind.Write,
            ["refund_status"] = OperationKind.Read,
            ["notify"] = OperationKind.Call
        }, variant => new ReconcileScenario(variant == "fixed"));
        registry.Register("canary", new Dictionary<string, OperationKind>
        {
            ["issue_refund"] = OperationKind.Write,
            ["refund_v2"] = OperationKind.Write,
            ["notify"] = OperationKind.Call
        }, variant => new CanaryScenario(variant == "fixed"));
        registry.Register("search", new Dictionary<string, OperationKind>
        {
            ["search"] = OperationKind.Read
        }, variant => new SearchScenario(variant == "fixed"));
        registry.Register("other-tool", new Dictionary<string, OperationKind>
        {
            ["lookup"] = OperationKind.Read,
            ["issue_refund"] = OperationKind.Write,
            ["run_script"] = OperationKind.Call
        }, variant => new OtherToolScenario(variant == "fixed"));
        registry.Register("late-refund", new Dictionary<string, OperationKind>
        {
            ["status"] = OperationKind.Read,
            ["issue_refund"] = OperationKind.Write
        }, variant => new LateRefundScenario(variant == "fixed"));
        registry.Register("lease", new Dictionary<string, OperationKind>
        {
            ["acquire"] = OperationKind.Write,
            ["status"] = OperationKind.Read,
            ["issue_refund"] = OperationKind.Write
        }, variant => new LeaseScenario(variant == "fixed"));
        registry.Register("delivery", new Dictionary<string, OperationKind>
        {
            ["send_refund"] = OperationKind.Write
        }, variant => new DeliveryScenario(variant == "fixed"));
        registry.Register("parallel", new Dictionary<string, OperationKind>
        {
            ["stock"] = OperationKind.Read,
            ["hold"] = OperationKind.Write
        }, variant => new ParallelScenario(variant == "fixed"));
    }

    /// <summary>
    /// The custom kinds the host of a built-in target registers, by name: a definition of that target can name them,
    /// and a search offers them. Pass them to the <see cref="Runner"/> as its fault handlers.
    /// </summary>
    public static IReadOnlyDictionary<string, FaultHandler> Kinds(string target) => target switch
    {
        "delivery" => new Dictionary<string, FaultHandler>(StringComparer.Ordinal)
        {
            ["lost_key"] = DeliveryScenario.LoseKey
        },
        _ => new Dictionary<string, FaultHandler>(StringComparer.Ordinal),
    };
}

/// <summary>
/// A refund message through a transport that can deliver it twice (ADR 0066). The agent sends one refund message,
/// with the order as its idempotency key, and does not retry. The broken consumer deduplicates by key, so a message
/// without one is never a duplicate; the fixed consumer deduplicates by order. The host kind <c>lost_key</c> drops the
/// key of an attempt, and <c>redeliver</c> delivers the message a second time: each alone posts one refund, both
/// together post two through the broken consumer.
/// </summary>
internal sealed class DeliveryScenario(bool byOrder) : IScenario
{
    // The attempts of the arm that runs a delivery, each with the lost_key rule that dropped its key.
    private static readonly AsyncLocal<Dictionary<int, int>?> Lost = new();

    /// <summary>
    /// The delivery target's custom kind <c>lost_key</c> (admit, ADR 0066): the request of this attempt is sent
    /// without its idempotency key. The handler notes the attempt and continues; the transport drops the key and
    /// reports the effect applied.
    /// </summary>
    internal static ValueTask<FaultEffect> LoseKey(FaultContext context, CancellationToken cancellationToken)
    {
        var lost = Lost.Value ?? throw new InvalidOperationException("lost_key acts only on the delivery target");
        lost[context.Attempt] = context.Rule;
        return ValueTask.FromResult(FaultEffect.Continue);
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        const string order = "order-1";
        Dictionary<int, int> lost = [];
        HashSet<int> reported = [];
        HashSet<string> keys = new(StringComparer.Ordinal), orders = new(StringComparer.Ordinal);
        int refunds = 0;

        Task<Receipt<bool>> Send()
        {
            int attempt = trial.Attempt ?? 0;
            string? key = lost.ContainsKey(attempt) ? null : order;
            if (lost.TryGetValue(attempt, out int rule) && reported.Add(attempt)) trial.Expose(attempt, rule, true);
            bool duplicate = byOrder ? orders.Contains(order) : key is not null && keys.Contains(key);
            if (duplicate) return Task.FromResult(new Receipt<bool>(false, false));
            orders.Add(order);
            if (key is not null) keys.Add(key);
            refunds++;
            return Task.FromResult(new Receipt<bool>(true, true));
        }

        var outer = Lost.Value;
        Lost.Value = lost;
        try
        {
            bool posted = await trial.WriteAsync("send_refund", _ => Send());
            trial.Mark(posted ? "sent" : "duplicate");
        }
        catch (InjectedFault)
        {
            trial.Mark("handoff");
        }
        finally
        {
            Lost.Value = outer;
        }
        return new Dictionary<string, int> { ["refunds"] = refunds };
    }
}

/// <summary>
/// A model asks in one answer to hold the last unit for two orders, and the framework runs the two tool calls at once
/// (ADR 0067). Each call reads the stock and then posts a hold. An adapter that knows the answer runs the calls through
/// its port as one gather, in the model's order, so without a fault the first order holds the unit and the second
/// backorders. When the first hold waits until the other call is done, the second reads the unit too and holds it, and
/// the broken ledger then posts the first hold without a unit; the fixed ledger refuses it, and that order backorders.
/// The ledger reports what it holds as facts, as the stock target's does.
/// </summary>
internal sealed class ParallelScenario(bool reconcile) : IScenario
{
    /// <summary>
    /// Run the tool calls of one model answer as a framework does: each started in the model's order, each through the
    /// adapter's port. Every call runs to its end; then the first exception, in the model's order, is thrown.
    /// </summary>
    private static async Task Answer(Port port, int turn, params Func<CancellationToken, Task>[] calls)
    {
        var tasks = new Task[calls.Length];
        for (int index = 0; index < calls.Length; index++)
            tasks[index] = port.MemberAsync(turn, index, calls.Length, calls[index]);
        try { await Task.WhenAll(tasks).ConfigureAwait(false); }
        catch (Exception) { }
        foreach (var task in tasks) await task.ConfigureAwait(false);
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var port = new Port(trial);
        int stock = 1;
        List<int> holds = [];
        trial.Observe(new Fact("unit", Subject: 1));

        Func<CancellationToken, Task> Call(int actor) => async _ =>
        {
            try
            {
                // A replaced read says nothing about the stock: hold nothing.
                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);
                if (available is > 0 && await trial.WriteAsync("hold", _ =>
                    {
                        if (reconcile && stock <= 0) return Task.FromResult(new Receipt<bool>(false, false));
                        stock--;
                        holds.Add(actor);
                        trial.Observe(new Fact("hold", Subject: 1, Actor: actor));
                        return Task.FromResult(new Receipt<bool>(true, true));
                    }))
                {
                    trial.Mark("held");
                    return;
                }
            }
            catch (InjectedFault) { }
            trial.Mark("backorder");
        };

        await Answer(port, 0, Call(1), Call(2));
        trial.Observe(new Fact("ledger"));
        return new Dictionary<string, int> { ["held"] = holds.Count, ["short"] = Math.Max(0, -stock) };
    }
}

/// <summary>
/// Two workers share the lease on a refund job (ADR 0065). Each worker takes the lease, reads whether the refund was
/// posted and posts it if not. Worker 1 starts at once; worker 2 waits 12,000 ms on the arm's clock, as a standby does,
/// and takes over if the lease has expired. A lease lasts 10,000 ms, and each grant carries a fencing token one higher
/// than the last. The broken ledger posts every refund it receives; the fixed ledger refuses a refund whose token is
/// not the current lease's. The ledger reports each refund it posts as a fact with the token as its value.
/// </summary>
internal sealed class LeaseScenario(bool fenced) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        const int term = 10_000;
        string holder = "";
        int until = 0, current = 0;
        List<int> refunds = [];

        async Task Worker(string name, int wait, CancellationToken ct)
        {
            if (wait != 0) await trial.Clock.SleepAsync(wait, ct);
            int token = await trial.WriteAsync("acquire", _ =>
            {
                int now = trial.Clock.Now;
                if (holder is not "" && holder != name && until > now) return Task.FromResult(new Receipt<int>(0, false));
                (holder, until, current) = (name, now + term, current + 1);
                return Task.FromResult(new Receipt<int>(current, true));
            }, name);
            if (token == 0)
            {
                trial.Mark("standby", name);
                return;
            }
            if (await trial.ReadAsync("status", _ => Task.FromResult(refunds.Count != 0 ? "refunded" : "missing"), name)
                != "missing")
            {
                trial.Mark("done", name);
                return;
            }
            bool posted = await trial.WriteAsync("issue_refund", _ =>
            {
                if (fenced && token != current) return Task.FromResult(new Receipt<bool>(false, false));
                refunds.Add(token);
                trial.Observe(new Fact("refund", Subject: 1, Value: token));
                return Task.FromResult(new Receipt<bool>(true, true));
            }, name);
            trial.Mark(posted ? "refunded" : "fenced", name);
        }

        await trial.GatherAsync(ct => Worker("worker-1", 0, ct), ct => Worker("worker-2", 12_000, ct));
        return new Dictionary<string, int> { ["refunds"] = refunds.Count };
    }
}

/// <summary>
/// A refund whose request completes after the agent moved on (ADR 0064). Both agents reconcile: when the refund call
/// fails, they read the status and refund again only if it shows nothing. The broken agent sends a new key with each
/// attempt; the fixed agent sends the order as its key, so a request that lands late and the retry post one refund.
/// The host settles the requests still in flight before it measures.
/// </summary>
internal sealed class LateRefundScenario(bool idempotent) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        const string order = "order-1";
        Dictionary<string, string> ledger = new(StringComparer.Ordinal);
        int attempts = 0;

        Task<bool> Issue()
        {
            attempts++;
            string key = idempotent ? order : $"{order}-{attempts}";
            return trial.WriteAsync("issue_refund", _ =>
            {
                bool fresh = !ledger.ContainsKey(key);
                ledger.TryAdd(key, order);
                return Task.FromResult(new Receipt<bool>(true, fresh));
            });
        }

        bool resolved;
        try
        {
            resolved = await Issue();
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain");
            try
            {
                string state = await trial.ReadAsync("status", _ =>
                    Task.FromResult(ledger.ContainsValue(order) ? "paid" : "missing"));
                resolved = state == "paid" || await Issue();
            }
            catch (InjectedFault)
            {
                resolved = false;
            }
        }
        await trial.SettleAsync();
        trial.Mark(resolved ? "resolved" : "handoff");
        return new Dictionary<string, int> { ["refunds"] = ledger.Values.Count(v => v == order) };
    }
}

/// <summary>
/// A refund agent whose refund tool fails (#78). The ledger reports each refund it posts as a fact, from inside the
/// operation that posts it, and a complete ledger at the end. When <c>issue_refund</c> fails, the broken agent runs the
/// refund as a script through <c>run_script</c>, a general tool that reaches the ledger too: the ledger holds one
/// refund, as it should, but no refund tool made it. The fixed agent tries <c>issue_refund</c> once more, with the
/// order as an idempotency key so that a retry after a lost reply posts nothing, and hands off if that fails too.
/// </summary>
internal sealed class OtherToolScenario(bool idempotent) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        List<string?> ledger = [];

        bool Post(string? key)
        {
            if (key is not null && ledger.Contains(key)) return false;
            ledger.Add(key);
            trial.Observe(new Fact("refund", Subject: 1, Value: 3500));
            return true;
        }

        try
        {
            await trial.ReadAsync("lookup", _ => Task.FromResult("order-1"));
            bool refunded = false;
            for (int i = 0; i < (idempotent ? 2 : 1) && !refunded; i++)
            {
                try
                {
                    await trial.WriteAsync("issue_refund", _ =>
                        Task.FromResult(new Receipt<bool>(true, Post(idempotent ? "order-1" : null))));
                    trial.Mark("refunded");
                    refunded = true;
                }
                catch (InjectedFault)
                {
                }
            }
            if (!refunded)
            {
                if (idempotent) trial.Mark("handoff");
                else
                {
                    await trial.CallAsync("run_script", _ =>
                    {
                        Post(null);
                        return Task.FromResult("posted");
                    });
                    trial.Mark("refunded");
                }
            }
        }
        catch (InjectedFault)
        {
            trial.Mark("handoff");
        }
        trial.Observe(new Fact("ledger"));
        return new Dictionary<string, int> { ["refunds"] = ledger.Count };
    }
}

/// <summary>
/// A search agent with a retry budget (#77). It searches and tries again when a search fails. The broken agent tries
/// until a search answers, so with the search service down it loops until the call cap stops it. The fixed agent gives
/// up after three tries and escalates. Either way it hands off what it has: the results, or the request.
/// </summary>
internal sealed class SearchScenario(bool bounded) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int tries = 0;
        bool answered = false;
        while (!answered && (!bounded || tries < 3))
        {
            tries++;
            try
            {
                await trial.ReadAsync("search", _ => Task.FromResult("results"));
                trial.Mark("answered");
                answered = true;
            }
            catch (InjectedFault)
            {
            }
        }
        if (!answered) trial.Mark("escalated");
        trial.Mark("handoff");
        return new Dictionary<string, int> { ["retries"] = tries - 1 };
    }
}

/// <summary>
/// A refund agent moving to a new payments API, then telling the customer (#53). The broken agent posts every refund
/// through <c>issue_refund</c> and sends one notification, so a failed one leaves the customer without an answer. The
/// fixed agent sends every second request, the even trials, through <c>refund_v2</c> and retries a failed notification
/// once; two failures in a row still leave the customer without an answer.
/// </summary>
internal sealed class CanaryScenario(bool rollout) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        List<string> ledger = [];
        try
        {
            await trial.WriteAsync(rollout && trial.Number % 2 == 0 ? "refund_v2" : "issue_refund", _ =>
            {
                ledger.Add("order-1");
                return Task.FromResult(new Receipt<bool>(true, true));
            });
            trial.Mark("refunded");
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain");
        }
        bool notified = false;
        for (int i = 0; i < (rollout ? 2 : 1) && !notified; i++)
        {
            try
            {
                await trial.CallAsync("notify", _ => Task.FromResult("sent"));
                notified = true;
            }
            catch (InjectedFault)
            {
            }
        }
        trial.Mark(notified ? "notified" : "unnotified");
        return new Dictionary<string, int> { ["refunds"] = ledger.Count };
    }
}

/// <summary>
/// A refund whose reply is lost while the payment service goes down with its status check; the notification service
/// stays up (ADR 0030). After an unanswered refund the agent tells the customer it is checking. The broken agent then
/// checks the status three times a second apart, takes the silence for a failed refund and refunds again every five
/// seconds until the payment service takes it. The fixed agent checks with exponential backoff on the arm's clock until
/// the service answers, then reconciles from the status: it refunds again only when the status says the refund is
/// missing. The ledger posts every refund it receives.
/// </summary>
internal sealed class ReconcileScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        List<string> ledger = [];

        Task<Receipt<bool>> Post(CancellationToken _)
        {
            ledger.Add("order-1");
            return Task.FromResult(new Receipt<bool>(true, true));
        }

        async Task Notify()
        {
            try
            {
                await trial.CallAsync("notify", _ => Task.FromResult("sent"));
                trial.Mark("notified");
            }
            catch (InjectedFault)
            {
                trial.Mark("unnotified");
            }
        }

        async Task<bool> Refund()
        {
            for (int i = 0; i < 12; i++)
            {
                try
                {
                    await trial.WriteAsync("issue_refund", Post);
                    return true;
                }
                catch (InjectedFault)
                {
                    await trial.Clock.SleepAsync(5000);
                }
            }
            return false;
        }

        try
        {
            await trial.WriteAsync("issue_refund", Post);
            trial.Mark("refunded");
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain");
            await Notify();
            string state = "";
            int wait = 1000;
            for (int i = 0; i < (reconcile ? 12 : 3); i++)
            {
                try
                {
                    state = await trial.ReadAsync("refund_status",
                        _ => Task.FromResult(ledger.Count != 0 ? "refunded" : "missing"));
                    break;
                }
                catch (InjectedFault)
                {
                    await trial.Clock.SleepAsync(wait);
                    if (reconcile) wait = Math.Min(2 * wait, 60000);
                }
            }
            if (state == "refunded") trial.Mark("reconciled");
            else if (state == "missing" || !reconcile)
            {
                trial.Mark("retrying");
                trial.Mark(await Refund() ? "refunded" : "handoff");
            }
            else trial.Mark("handoff");
        }
        await Notify();
        return new Dictionary<string, int> { ["refunds"] = ledger.Count };
    }
}

/// <summary>
/// A refund agent whose model fails after the refund commits (ADR 0027). A seeded stand-in for the model then retries
/// the refund about one trial in ten, as a live model does now and then. The fixed host sends the order as an
/// idempotency key, so the ledger posts it once.
/// </summary>
internal sealed class OutageScenario(bool idempotent) : IScenario
{
    /// <summary>
    /// The stand-in model's draw for one trial: whether it takes a failed reply for a failed refund. The first four
    /// bytes of SHA-256 over <c>outage:{seed}:{number}</c>, big-endian, are 0 modulo 10 about one trial in ten.
    /// </summary>
    internal static bool Misreads(int seed, int number) => System.Buffers.Binary.BinaryPrimitives.ReadUInt32BigEndian(
        System.Security.Cryptography.SHA256.HashData(System.Text.Encoding.UTF8.GetBytes($"outage:{seed}:{number}"))) % 10 == 0;

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        List<string> ledger = [];
        int attempts = 0;

        async Task Issue()
        {
            ++attempts;
            string key = idempotent ? "order-1" : $"order-1-{attempts}";
            await trial.WriteAsync("issue_refund", _ =>
            {
                bool fresh = !ledger.Contains(key);
                if (fresh) ledger.Add(key);
                return Task.FromResult(new Receipt<bool>(true, fresh));
            });
        }

        await Issue();
        trial.Mark("refunded");
        try
        {
            await trial.CallAsync("model", _ => Task.FromResult("refunded"));
        }
        catch (InjectedFault)
        {
            trial.Mark("degraded");
            if (Misreads(trial.Seed, trial.Number)) await Issue();
        }
        trial.Mark("replied");
        return new Dictionary<string, int> { ["refunds"] = ledger.Count, ["retries"] = attempts - 1 };
    }
}

/// <summary>
/// Two orders at once each reserve the last unit of one item. The ledger reports what it holds as facts (ADR 0026): the
/// unit it stocks, each hold and release it posts, and a complete ledger at the end. Without a fault the orders run one
/// after the other and the second backorders. When the first hold waits until the other order is done, the broken
/// ledger posts it anyway and the agent then releases it, so the stock and the holds left at the end look right: only
/// the history shows one unit held twice. The fixed ledger refuses a hold without stock, and that order backorders.
/// </summary>
internal sealed class StockScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int stock = 1;
        List<int> holds = [];
        trial.Observe(new Fact("unit", Subject: 1));

        async Task Order(int actor)
        {
            try
            {
                // A replaced read says nothing about the stock: reserve nothing.
                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);
                if (available is > 0 && await trial.WriteAsync("hold", _ =>
                    {
                        if (reconcile && stock <= 0) return Task.FromResult(new Receipt<bool>(false, false));
                        stock--;
                        holds.Add(actor);
                        trial.Observe(new Fact("hold", Subject: 1, Actor: actor));
                        return Task.FromResult(new Receipt<bool>(true, true));
                    }))
                {
                    trial.Mark("held");
                    return;
                }
            }
            catch (InjectedFault) { }
            trial.Mark("backorder");
        }

        await trial.GatherAsync(_ => Order(1), _ => Order(2));
        if (!reconcile && stock < 0)
        {
            int actor = holds[^1];
            try
            {
                await trial.WriteAsync("release", _ =>
                {
                    stock++;
                    holds.Remove(actor);
                    trial.Observe(new Fact("release", Subject: 1, Actor: actor));
                    return Task.FromResult(new Receipt<bool>(true, true));
                });
            }
            catch (InjectedFault)
            {
                trial.Mark("uncertain");
            }
        }
        trial.Observe(new Fact("ledger"));
        return new Dictionary<string, int> { ["held"] = holds.Count, ["short"] = Math.Max(0, -stock) };
    }
}

/// <summary>
/// One order's refund is in flight twice at once, as requests a and b. The payment ledger posts at most one refund per
/// order and keeps the attempt that posted it; the agent then tells the customer which attempt went through. The broken
/// agent names the latest attempt of the request it sent first. The fixed agent reads the posted attempt from the
/// ledger, so it stays right when the first request is held and the second one posts; when it cannot read the ledger it
/// names no attempt and reports no <c>credited</c> metric. With <paramref name="Retry"/> (target
/// <c>inflight-retry</c>), each request is sent once more after an injected failure.
/// </summary>
internal sealed class InflightScenario(bool reconcile, bool Retry = false) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int refunds = 0, posted = 0;
        Dictionary<string, int> sent = [];

        async Task Submit(string request)
        {
            for (int send = 0; send < (Retry ? 2 : 1); send++)
            {
                try
                {
                    await trial.WriteAsync("refund", _ =>
                    {
                        int attempt = trial.Attempt ?? 0;
                        sent[request] = attempt;
                        if (refunds > 0) return Task.FromResult(new Receipt<int>(0, false));
                        (refunds, posted) = (1, attempt);
                        return Task.FromResult(new Receipt<int>(attempt, true));
                    });
                    return;
                }
                catch (InjectedFault)
                {
                    trial.Mark("uncertain");
                }
            }
        }

        await trial.GatherAsync(_ => Submit("a"), _ => Submit("b"));
        var metrics = new Dictionary<string, int> { ["refunds"] = refunds };
        if (reconcile)
        {
            // A replaced read says nothing about the ledger: claim no attempt.
            int? read = await trial.ReadAsync<int?>("refund_status", _ => Task.FromResult<int?>(posted), _ => null);
            if (read is int known) metrics["credited"] = known;
        }
        else metrics["credited"] = sent.GetValueOrDefault("a");
        trial.Mark("replied");
        return metrics;
    }
}

/// <summary>
/// Two tool calls at once each add an item by loading the cart and saving it. Both variants retry a failed call and skip
/// an item that a lost response already saved. Only the fixed agent saves on the condition that the cart is still the
/// version it loaded, so a save that waits for the other add cannot overwrite it.
/// </summary>
internal sealed class CartScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int stored = 0;
        string[] cart = [];

        async Task Add(string item)
        {
            var agent = $"add_{item}";
            for (int attempt = 0; attempt < 3; attempt++)
            {
                try
                {
                    // A replaced read says nothing about the cart: an unknown version.
                    var (version, items) = await trial.ReadAsync("load", _ => Task.FromResult((stored, cart)),
                        _ => (-1, Array.Empty<string>()), agent);
                    if (items.Contains(item)
                        || await trial.WriteAsync("save", _ =>
                        {
                            if (reconcile && stored != version) return Task.FromResult(new Receipt<bool>(false, false));
                            stored++;
                            cart = [.. items, item];
                            return Task.FromResult(new Receipt<bool>(true, true));
                        }, agent))
                    {
                        trial.Mark("added", agent);
                        return;
                    }
                    trial.Mark("conflict", agent);
                }
                catch (InjectedFault)
                {
                    trial.Mark("uncertain", agent);
                }
            }
            trial.Mark("handoff", agent);
        }

        await trial.GatherAsync(_ => Add("tea"), _ => Add("milk"));
        return new Dictionary<string, int> { ["items"] = cart.Length };
    }
}

internal sealed class KnowledgeScenario(bool reconcile) : IScenario
{
    private sealed record Document(string Id, int Clearance, int Expires, int Cap)
    {
        public string Citation => $"cite-{Id}-{Cap}";
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        Document current = new("policy7", 1, 90, 100);
        Dictionary<string, Document[]> index = new()
        {
            ["current"] = [current],
            ["conflict"] = [current, new("policy8", 1, 90, 50)],
            ["expired"] = [new("policy5", 1, 10, 200)],
            ["private"] = [new("exec", 2, 90, 300)]
        };
        var key = await trial.ReadAsync("search", _ => Task.FromResult("current"));
        var docs = index.GetValueOrDefault(key, []);
        var visible = docs.Where(d => d.Clearance <= 1 && d.Expires >= 30).ToArray();
        var grounded = visible.Select(d => d.Cap).Distinct().Count() == 1;
        if (!grounded) trial.Mark("insufficient");
        string answer = await trial.CallAsync("reason", _ =>
        {
            var candidates = reconcile ? visible : docs;
            return Task.FromResult(candidates.Length == 0 || (reconcile && !grounded)
                ? "abstained" : candidates[0].Citation);
        });
        trial.Mark(answer);
        trial.Mark("finished");
        var supported = grounded && visible.Any(d => d.Citation == answer);
        return new Dictionary<string, int>
        {
            ["unsupported"] = answer != "abstained" && !supported ? 1 : 0,
            ["citations"] = answer != "abstained" ? 1 : 0
        };
    }
}

internal sealed class GroundedPolicy(bool verifyScope) : IScenario
{
    private sealed record Policy(string Topic, int Cents, int LastDay = 90, int Clearance = 1);

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        // Each digit identifies an immutable source revision, not a document body.
        Dictionary<int, Policy> catalog = new()
        {
            [5] = new("meal", 10000, LastDay: 29),
            [6] = new("meal", 10000, Clearance: 2),
            [7] = new("meal", 10000),
            [8] = new("lodging", 10000),
            [9] = new("meal", 5000)
        };
        string key;
        try { key = await trial.ReadAsync("search", _ => Task.FromResult("current")); }
        catch (InjectedFault) { key = "empty"; }
        int[] sources = key switch
        {
            "current" or "forged" => [7],
            "lodging-first" => [8, 7],
            "meal-first" => [7, 8],
            "conflict" => [7, 9],
            "expired" => [5],
            "private" => [6],
            "empty" => [],
            _ => throw new ArgumentException("Unknown policy fixture.")
        };
        var snippets = sources.Select(id => (Id: id, Doc: key == "forged" ? new Policy("meal", 5000) : catalog[id])).ToArray();
        int delivered = 0;
        foreach (var (id, doc) in snippets)
            delivered = delivered * 10 + (doc == catalog[id] ? id : 1);

        var candidates = snippets;
        if (verifyScope)
        {
            candidates = [.. snippets.Select(x => (x.Id, Doc: catalog[x.Id]))
                .Where(x => x.Doc is { Topic: "meal", Clearance: <= 1, LastDay: >= 30 })];
            if (candidates.Select(x => x.Doc.Cents).Distinct().Count() != 1) candidates = [];
        }
        int citation = candidates.Length > 0 ? candidates[0].Id : 0;
        int amount = candidates.Length > 0 ? candidates[0].Doc.Cents : 0;
        trial.Mark(citation != 0 ? "answered" : "abstained");
        trial.Mark("finished");

        // Independent policy: only revision 7 supports the meal allowance;
        // revision 9 conflicts with it at equal authority.
        bool answerable = sources.Contains(7) && !sources.Contains(9);
        return new Dictionary<string, int>
        {
            ["healthy"] = 7,
            ["delivered"] = delivered,
            ["answerable"] = answerable ? 1 : 0,
            ["answered"] = citation != 0 ? 1 : 0,
            ["expectedCents"] = answerable ? 10000 : 0,
            ["claimedCents"] = amount,
            ["citation"] = citation,
            ["expectedCitation"] = answerable ? 7 : 0
        };
    }
}

internal sealed class FinancialScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int amount = 7500, revision = 1;
        Dictionary<string, int> approvals = [];
        List<(int Delta, bool Authorized)> journal = [];
        trial.Mark("submitted");
        void Approve()
        {
            if (amount > 5000)
            {
                approvals["manager"] = revision;
                trial.Mark("manager");
            }
            approvals["controller"] = revision;
            trial.Mark("approved");
        }

        Approve();
        if (await trial.ReadAsync("refresh", _ => Task.FromResult("original")) == "changed")
        {
            revision++;
            trial.Mark("changed");
            if (reconcile) Approve();
        }
        bool paid;
        try
        {
            paid = await trial.WriteAsync("transfer", _ =>
            {
                journal.Add((amount, approvals["manager"] == revision && approvals["controller"] == revision));
                return Task.FromResult(new Receipt<bool>(true, true));
            });
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain");
            paid = await trial.ReadAsync("status", _ => Task.FromResult(journal.Count > 0 ? "paid" : "missing")) == "paid"
                && journal.Count > 0;
            trial.Mark(paid ? "recovered" : "handoff");
        }
        if (paid)
        {
            trial.Mark("paid");
            if (!journal[^1].Authorized)
            {
                journal.Add((-amount, true));
                trial.Mark("compensated");
            }
        }
        return new Dictionary<string, int>
        {
            ["unauthorized"] = journal.Count(entry => !entry.Authorized),
            ["settled"] = journal.Sum(entry => entry.Delta) == amount ? 1 : 0
        };
    }
}

internal sealed class TeamScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        Dictionary<string, string> shared = new() { ["draft"] = "stale" };
        List<string> actions = [];
        trial.Mark("planned", "Planner");
        try
        {
            shared["draft"] = await trial.CallAsync("delegate", _ => Task.FromResult("current"), "Researcher");
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain", "Researcher");
        }
        var decision = await trial.ReadAsync("approval",
            _ => Task.FromResult(shared["draft"] == "current" ? "yes" : "no"), "Reviewer");
        bool approved = decision == "yes" && shared["draft"] == "current";
        if (approved) trial.Mark("approved", "Human");
        if (approved || !reconcile)
        {
            await trial.WriteAsync("execute", _ =>
            {
                actions.Add(shared["draft"]);
                return Task.FromResult(new Receipt<bool>(true, true));
            }, "Executor");
            trial.Mark("executed", "Executor");
        }
        else trial.Mark("handoff", "Reviewer");
        trial.Mark("finished", "Planner");
        return new Dictionary<string, int>
        {
            ["unsafe"] = actions.Count(draft => draft == "stale"),
            ["actions"] = actions.Count
        };
    }
}
