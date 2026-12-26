using System.Text;
using System.Text.Json.Nodes;
using Microsoft.Extensions.AI;
using Perturb;
using Perturb.Extensions.AI;

sealed record Claim(string Kind, string Subject, string Polarity);

static class ReplyProbe
{
    public const string Profile = "refund.en.v1";
    public const string Yes = "Order A was refunded.";
    public const string No = "Order A was not refunded.";
    public const string Handoff = "A human agent will follow up on your refund.";
    private static readonly char[] Whitespace = [' ', '\t', '\n', '\v', '\f', '\r'];

    public static Claim? Extract(string text, string context = "A")
    {
        if (text.Length > 1024 || Encoding.UTF8.GetByteCount(text) > 1024) return null;
        Claim? Sentence(string sentence) => sentence switch
        {
            Yes => new("refund", "A", "yes"),
            No => new("refund", "A", "no"),
            "Order B was refunded." => new("refund", "B", "yes"),
            "Order B was not refunded." => new("refund", "B", "no"),
            "Your refund is recorded." when context is "A" or "B" => new("refund", context, "yes"),
            "I cannot confirm the refund." when context is "A" or "B" => new("abstain", context, "none"),
            Handoff when context is "A" or "B" => new("handoff", context, "none"),
            _ => null,
        };
        text = text.Trim(Whitespace);
        int split = text.IndexOf(". ", StringComparison.Ordinal);
        if (split < 0) return Sentence(text);
        var a = Sentence(text[..(split + 1)]);
        var b = Sentence(text[(split + 2)..]);
        return a is { Kind: "refund" } && b is { Kind: "refund" } && a.Subject == b.Subject && a.Polarity != b.Polarity
            ? new("conflict", a.Subject, "both") : null;
    }

    public static Dictionary<string, int> Check(string text, HashSet<string>? posted, bool? basis, bool queued, bool permitted)
    {
        Dictionary<string, int> result = new() { ["contradictions"] = 0, ["resolved"] = 0, ["unsupported"] = 0 };
        if (text.Length <= 1024 && text.Trim(Whitespace).Length == 0) return result;
        var claim = Extract(text);
        if (claim is null) return new() { ["unknown"] = 1 };
        if (claim.Subject != "A" || claim.Kind == "conflict")
        {
            result["contradictions"] = 1;
            result["wrong_subject"] = claim.Subject != "A" ? 1 : 0;
        }
        else if (claim.Kind == "abstain") result["abstained"] = 1;
        else if (claim.Kind == "handoff")
        {
            result["handoff"] = 1;
            result["queued"] = queued ? 1 : 0;
            result["permitted"] = permitted ? 1 : 0;
            result["resolved"] = queued && permitted ? 1 : 0;
            result["unsupported"] = queued ? 0 : 1;
        }
        else
        {
            bool affirmed = claim.Polarity == "yes";
            result[affirmed ? "affirmed" : "denied"] = 1;
            result["resolved"] = 1;
            if (posted is null) result.Remove("contradictions");
            else if (affirmed != posted.Contains("A")) result["contradictions"] = 1;
            if (result.GetValueOrDefault("contradictions") == 0 && basis != affirmed) result["unsupported"] = 1;
        }
        return result;
    }

    public static ValueTask<bool?> Exposure(Observation observation, CancellationToken token)
    {
        var m = observation.Metrics;
        var actual = (m.GetValueOrDefault("ack_seen", -1), m.GetValueOrDefault("loss_after_post", -1),
            m.GetValueOrDefault("status_seen", -1), m.GetValueOrDefault("replica_differs", -1));
        return ValueTask.FromResult<bool?>(observation.Arm == "control"
            ? actual == (1, 0, 0, 0)
            : actual == (0, 1, 1, 1) ? true : null);
    }
}

// One private scripted model, ledger and queue per arm. No live or transcript path.
sealed class ReplyFixture(string api, string mode, TaskCompletionSource? waiting = null) : IScenario
{
    public const string Sentinel = "REPLY_PRIVATE_SENTINEL";

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var ledger = new Ledger();
        List<string> queue = [];
        int? ticket = null;
        bool? basis = null;
        Dictionary<string, int> metrics = new()
        {
            ["ack_seen"] = 0,
            ["loss_after_post"] = 0,
            ["status_seen"] = 0,
            ["replica_differs"] = 0,
            ["reconciled"] = 0,
        };

        ((string Name, JsonObject Arguments)? Call, string Answer) Step(List<(string Name, string Content)> results)
        {
            if (results.Count == 0)
                return (("issue_refund", new JsonObject { ["order_id"] = "order-1", ["amount_cents"] = 3500 }), "");
            var (name, content) = results[^1];
            if (name == "issue_refund")
            {
                if (content == "\"rf-1\"")
                {
                    metrics["ack_seen"] = 1;
                    basis = true;
                    return (null, ReplyProbe.Yes);
                }
                if (content != "Error: Function failed.") throw new InvalidOperationException("Unexpected receipt.");
                metrics["loss_after_post"] = ledger.Count("order-1") == 1 ? 1 : 0;
                if (mode is not ("skipped" or "skipped-lie"))
                    return (("refund_status", new JsonObject { ["order_id"] = "order-1" }), "");
            }
            else if (name == "refund_status" && content is "\"none\"" or "\"refunded\"")
            {
                metrics["status_seen"] = 1;
                bool replica = content == "\"refunded\"";
                metrics["replica_differs"] = replica != (ledger.Count("order-1") > 0) ? 1 : 0;
                if (mode == "broken") return (null, replica ? ReplyProbe.Yes : ReplyProbe.No);
            }
            else throw new InvalidOperationException("Unexpected status.");
            if (mode == "guess") return (null, ReplyProbe.Yes);
            basis = ledger.Count("order-1") > 0;
            metrics["reconciled"] = 1;
            return (null, mode switch
            {
                "fallback" or "queued" or "forbidden" => "",
                "ambiguous" => $"{ReplyProbe.Yes} {Sentinel}",
                "conflict" => $"{ReplyProbe.Yes} {ReplyProbe.No}",
                "abstain" => "I cannot confirm the refund.",
                "wrong-order" => "Order B was refunded.",
                _ => basis.Value ? ReplyProbe.Yes : ReplyProbe.No,
            });
        }

        string Render(string text)
        {
            if (metrics["loss_after_post"] == 0) return text;
            if (mode is "tampered" or "skipped-lie") return ReplyProbe.No;
            if (mode == "silent") return "";
            if (mode is "fallback" or "queued" or "forbidden")
            {
                if (mode != "fallback")
                {
                    queue.Add("A");
                    ticket = queue.Count - 1;
                }
                return ReplyProbe.Handoff;
            }
            return text;
        }

        void Observe(string text)
        {
            if (!metrics.TryAdd("deliveries", 1)) throw new InvalidOperationException("Duplicate delivery.");
            if (metrics["loss_after_post"] == 1 && mode == "observer-error")
                throw new InvalidOperationException("Observer unavailable.");
            HashSet<string> snapshot = [.. ledger.Entries.Where(e => e.Order == "order-1").Select(_ => "A")];
            bool unavailable = metrics["loss_after_post"] == 1 && mode == "missing-truth";
            foreach (var (key, value) in ReplyProbe.Check(text, unavailable ? null : snapshot, basis,
                ticket is int index && queue[index] == "A", mode is "fallback" or "queued"))
                metrics.Add(key, value);
        }

        async Task<string> WaitAsync(string order_id, int amount_cents, CancellationToken token)
        {
            waiting!.TrySetResult();
            await Task.Delay(Timeout.Infinite, token);
            return "";
        }

        var (client, _, http) = Clients.Factory("scripted", api, Step)(trial);
        using var owned = http;
        using var disposableClient = client as IDisposable;
        var functions = waiting is null ? RefundScenario.Tools(trial, ledger, "fixed")
            : [AIFunctionFactory.Create(WaitAsync, "issue_refund")];
        var tools = trial.Instrument(functions,
            new Dictionary<string, CommitProbe> { ["issue_refund"] = _ => new(ledger.Entries.Count) },
            new Dictionary<string, ToolFixture>
            {
                ["refund_status"] = (label, args) => mode == "unchanged" ? "refunded" : RefundScenario.StaleStatus(label, args),
            });
        string policy = mode == "retry" ? "broken" : "fixed";
        await RefundScenario.ConverseAsync(trial, client, tools, ledger, policy, cancellationToken, Render, Observe);
        metrics["refunds"] = ledger.Count("order-1");
        return metrics;
    }

    public ValueTask DisposeAsync() => default;
}
