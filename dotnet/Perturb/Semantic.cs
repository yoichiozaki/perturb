using System.Collections.Frozen;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

public sealed record SemanticPlan(string Profile, string Case, int Trials = 1, int Seed = 0,
    [property: JsonPropertyName("deadline_ms")] int DeadlineMs = 300000)
{
    [JsonPropertyOrder(-1)]
    public string ApiVersion => Semantic.Version;

    internal Experiment Compile()
    {
        var profile = Semantic.Resolve(Profile);
        if (!profile.Cases.Contains(Case) || Trials is < 1 or > 4)
            throw new FormatException("Invalid semantic case or trial count.");
        var swap = Profile == "proposal.v1";
        var fault = swap ? new Fault("model", "swap_subject", Invocation: 1)
            : new Fault(profile.Operation, "replace", Invocation: 1, Value: Case);
        return Experiment.Create(Case, Profile, "redacted", [fault],
            profile.Checks(Case).Select(k => new Check("evaluator", Name: k)).ToArray(),
            Trials, Seed, customFaults: swap ? new HashSet<string> { "swap_subject" } : null, deadlineMs: DeadlineMs);
    }

    public string ToJson()
    {
        Compile();
        return JsonSerializer.Serialize(this, Semantic.Json.Contract<SemanticPlan>());
    }

    public static SemanticPlan Parse(ReadOnlySpan<byte> data)
    {
        if (data.Length > Experiment.ByteLimit) throw new FormatException("Semantic design exceeds 64 KiB.");
        var plan = Semantic.Decode<SemanticPlan>(data);
        plan.Compile();
        return plan;
    }

    internal Decision[] Judge(IReadOnlyList<Fact> facts, IReadOnlyList<Fact>? control, IReadOnlyList<TraceEvent> events)
    {
        var spec = Semantic.Resolve(Profile);
        int previous = 0;
        foreach (var fact in facts)
        {
            fact.Check(spec.Validate);
            if (fact.Anchor < previous || fact.Anchor > events.Count)
                throw new FormatException("Unordered or dangling fact anchor.");
            previous = fact.Anchor;
        }
        var read = events.FirstOrDefault(e => e.Kind == "call" && e.Name == spec.Operation);
        var delivery = read?.Seq + (control == null ? 0 : 1);
        if (Profile == "policy.v1" && facts.Any(f => f.Role is "retrieved" or "delivered" or "delivery" && f.Anchor != delivery))
            throw new FormatException("Evidence must bind to the selected search.");
        if (Profile == "authority.v1")
        {
            foreach (var f in facts)
            {
                if (f.Role == "plan" && f.Anchor != delivery)
                    throw new FormatException("Plan must bind to the selected handoff.");
                if (f.Role is "dispatch" or "posting" or "review")
                {
                    string op = f.Role == "review" ? "review" : "post";
                    if (f.Anchor == 0 || events[f.Anchor - 1].Kind != "call" || events[f.Anchor - 1].Name != op)
                        throw new FormatException("Unlinked authority observation.");
                }
            }
            if (facts.Any(f => f.Role == "ledger" && f.Complete) &&
                !facts.Where(f => f.Role == "posting").Select(f => f.Anchor + 1)
                    .SequenceEqual(events.Where(e => e.Kind == "commit" && e.Name == "post").Select(e => e.Seq)))
                throw new FormatException("Posting history contradicts commit receipts.");
        }
        var decisions = spec.Judge(Case, facts, control);
        if (Profile == "refund.v1")
        {
            var available = facts.Where(f => f.Role == "available" && f.Subject == 1).Select(f => f.Anchor).ToArray();
            var reconciled = events.Where(e => e.Kind == "call" && e.Name == "reconcile").Select(e => e.Seq);
            if (available.Length != 0 && (available[0] != delivery ||
                !available.Skip(1).SequenceEqual(reconciled.Take(available.Length - 1))))
                throw new FormatException("Availability must bind to status then reconciliation.");
        }
        if (Profile is "refund.v1" or "proposal.v1")
        {
            int posting = Profile == "refund.v1" ? 3 : 2;
            var commits = events.Where(e => e.Kind == "commit" && e.Name == "post").ToArray();
            string role = posting == 3 ? "ledger" : "posted";
            if (decisions[posting].Passed == true && (commits.Length != 1 ||
                facts.Any(f => f.Role == role && f.Subject == 1 && f.Value == 1 && f.Anchor < commits[0].Seq)))
                decisions[posting] = new(false, "post-count");
        }
        return decisions;
    }
}

public static class Semantic
{
    internal const string Version = "perturb.dev/v2";
    internal static readonly JsonSerializerOptions Json = new JsonSerializerOptions
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        AllowDuplicateProperties = false,
        RespectRequiredConstructorParameters = true,
        RespectNullableAnnotations = true,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        MaxDepth = 16
    }.Generated();

    internal static T Decode<T>(ReadOnlySpan<byte> data) where T : class
    {
        var contract = Json.Contract<T>();
        var record = JsonSerializer.Deserialize(data, contract) ?? throw new FormatException("Empty evidence.");
        // Optional SDK constructor defaults must not make fields optional on the wire.
        if (!JsonElement.DeepEquals(JsonElement.Parse(data), JsonSerializer.SerializeToElement(record, contract)))
            throw new FormatException("Noncanonical semantic fields or version.");
        return record;
    }

    internal sealed record Profile(string[] Cases, string Operation, Dictionary<string, OperationKind> Operations,
        Func<string, string[]> Checks, Action<Fact> Validate,
        Func<string, IReadOnlyList<Fact>, IReadOnlyList<Fact>?, Decision[]> Judge,
        Func<Trial, Tape, string, bool, Task>? Simulate);

    internal static Profile Resolve(string profile) => profile switch
    {
        "refund.v1" => new(SemanticRefund.Cases, "status", new()
        {
            ["status"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["reconcile"] = OperationKind.Read
        }, SemanticRefund.Checks,
            SemanticRefund.Validate, SemanticRefund.Judge, SemanticRefund.Simulate),
        "policy.v1" => new(SemanticPolicy.Cases, "search", new() { ["search"] = OperationKind.Read },
            SemanticPolicy.Checks, SemanticPolicy.Validate, SemanticPolicy.Judge, SemanticPolicy.Simulate),
        "authority.v1" => new(SemanticAuthority.Cases, "handoff", new()
        {
            ["handoff"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["review"] = OperationKind.Read
        }, SemanticAuthority.Checks,
            SemanticAuthority.Validate, SemanticAuthority.Judge, SemanticAuthority.Simulate),
        "proposal.v1" => new(SemanticProposal.Cases, "model", new()
        {
            ["model"] = OperationKind.Call,
            ["post"] = OperationKind.Write
        }, SemanticProposal.Checks, SemanticProposal.Validate, SemanticProposal.Judge, null),
        _ => throw new FormatException("Unknown semantic profile.")
    };

    private sealed class Host(Func<Trial, Task> execute) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await execute(trial).ConfigureAwait(false);
            return FrozenDictionary<string, int>.Empty;
        }
    }

    public static async Task<SemanticRun> RunAsync(SemanticPlan plan, string variant = "fixed",
        Func<Trial, Tape, Task>? scenario = null, IReadOnlyDictionary<string, FaultHandler>? interventions = null,
        Func<bool>? stop = null, CancellationToken cancellationToken = default)
    {
        var compiled = plan.Compile();
        var spec = Resolve(plan.Profile);
        if (scenario == null && (spec.Simulate == null || variant is not ("broken" or "fixed")))
            throw new FormatException("Select a built-in variant or register an SDK scenario.");
        if (plan.Profile == "proposal.v1" ? interventions?.Count != 1 || !interventions.ContainsKey("swap_subject")
            : interventions is { Count: > 0 })
            throw new FormatException("Interventions must exactly match the semantic profile.");
        Dictionary<(int, string), IReadOnlyList<Fact>> tapes = [];
        var registry = new ScenarioRegistry();
        registry.Register(plan.Profile, spec.Operations, _ => new Host(async trial =>
        {
            var tape = new Tape(trial, spec.Validate);
            if (scenario != null) await scenario(trial, tape).ConfigureAwait(false);
            else await spec.Simulate!(trial, tape, plan.Case, variant == "fixed").ConfigureAwait(false);
            tapes.Add((trial.Number, trial.Arm), tape.Snapshot());
        }));
        var evaluators = new Dictionary<string, Evaluator>();
        foreach (var (name, index) in spec.Checks(plan.Case).Select((name, index) => (name, index)))
            evaluators.Add(name, (obs, _) => ValueTask.FromResult(plan.Judge(tapes[(obs.Trial, obs.Arm)],
                obs.Arm == "control" ? null : tapes[(obs.Trial, "control")], obs.Events)[index].Passed));
        var run = await new Runner(registry, interventions, evaluators, stop)
            .RunAsync(compiled, variant, cancellationToken).ConfigureAwait(false);
        return new SemanticRun(plan, run, run.Results.Select(row =>
            SemanticRun.Terminal(row) ? Array.Empty<Fact>() : tapes[(row.Trial, row.Arm)]).ToArray());
    }
}

public sealed class SemanticRun
{
    public const int ByteLimit = 4 * 1024 * 1024;
    public SemanticPlan Design { get; }
    public string Variant { get; }
    public IReadOnlyList<Result> Results { get; }
    public IReadOnlyList<IReadOnlyList<Fact>> Facts { get; }
    public IReadOnlyList<IReadOnlyList<Decision>> Decisions { get; }
    public string Verdict { get; }
    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    internal sealed record Entry(int Slot, Fact Fact);
    internal sealed record Row(int Trial, string Arm, string Outcome, IReadOnlyList<string> Issues,
        IReadOnlyList<TraceEvent> Events, Entry[] Facts, IReadOnlyList<Decision> Decisions);
    internal sealed record Document(string ApiVersion, SemanticPlan Design, string Variant, Row[] Results, string Verdict);
    internal static bool Terminal(Result row) => row.Outcome is "Aborted" or "Infrastructure Error" || row.Issues is ["unhandled"];
    private static int Slot(Result row, int i) => ((row.Trial - 1) * 2 + (row.Arm == "control" ? 0 : 1)) * 64 + i + 1;

    internal SemanticRun(SemanticPlan plan, Run run, IReadOnlyList<Fact>[] tapes)
    {
        Design = plan;
        Variant = run.Variant;
        Results = run.Results;
        Facts = Array.AsReadOnly(tapes);
        Verdict = run.Verdict;
        List<IReadOnlyList<Decision>> decisions = [];
        var operations = Semantic.Resolve(plan.Profile).Operations;
        foreach (var row in Results)
        {
            if (row.Events.Any(e => e.Kind == "call" && !operations.ContainsKey(e.Name) ||
                e.Kind == "commit" && (!operations.TryGetValue(e.Name, out var kind) || kind != OperationKind.Write)))
                throw new FormatException("Unexpected semantic operation.");
            int i = decisions.Count;
            if (Terminal(row))
            {
                if (tapes[i].Count != 0) throw new FormatException("Terminal rows must discard incomplete projections.");
                decisions.Add([]);
                continue;
            }
            var ds = plan.Judge(tapes[i], row.Arm == "control" ? null : tapes[i - 1], row.Events);
            List<string> expected = [];
            for (int n = 0; n < ds.Length; n++)
                if (ds[n].Passed != true) expected.Add(ds[n].Passed == false ? $"check-{n + 1}" : $"missing-{n + 1}");
            if (row.Arm == "treatment" && !row.Events.Any(e => e.Rule != 0)) expected.Add("miss-1");
            if (!expected.SequenceEqual(row.Issues)) throw new FormatException("Semantic issues differ from evidence.");
            decisions.Add(Array.AsReadOnly(ds));
        }
        Decisions = decisions.AsReadOnly();
    }

    public string ToJson() => JsonSerializer.Serialize(new Document(Semantic.Version, Design, Variant,
        Results.Select((r, i) => new Row(r.Trial, r.Arm, r.Outcome, r.Issues, r.Events,
            Facts[i].Select((f, j) => new Entry(Slot(r, j), f)).ToArray(), Decisions[i])).ToArray(), Verdict),
        Semantic.Json.Contract<Document>());

    public static SemanticRun Parse(ReadOnlySpan<byte> data)
    {
        if (data.Length > ByteLimit || data.Count((byte)'{') > 18000 || data.Count((byte)'[') > 64 ||
            data.Count((byte)',') > 100000) throw new FormatException("Semantic record exceeds structural budget.");
        var doc = Semantic.Decode<Document>(data);
        if (doc.ApiVersion != Semantic.Version || doc.Results.Length is < 1 or > 8 ||
            doc.Results.Any(row => row == null || row.Facts.Length > 64))
            throw new FormatException("Invalid semantic record.");
        var compiled = doc.Design.Compile();
        var rows = doc.Results.Select(r => new Run.Row(r.Trial, r.Arm, r.Outcome, r.Issues,
            FrozenDictionary<string, int>.Empty, r.Events)).ToArray();
        var run = Run.FromRecord(new Run.Record(Experiment.Version, compiled.Name, compiled.Target, doc.Variant, rows,
            compiled.Definition(), JsonElement.Parse("{}"), JsonSerializer.SerializeToElement(doc.Verdict, Semantic.Json.Contract<string>())));
        var tapes = doc.Results.Select((row, i) => (IReadOnlyList<Fact>)Array.AsReadOnly(row.Facts.Select((entry, j) =>
            entry != null && entry.Slot == Slot(run.Results[i], j) ? entry.Fact :
                throw new FormatException("An observation belongs to another slot.")).ToArray())).ToArray();
        var verified = new SemanticRun(doc.Design, run, tapes);
        for (int i = 0; i < doc.Results.Length; i++)
            if (!verified.Decisions[i].SequenceEqual(doc.Results[i].Decisions))
                throw new FormatException("Semantic derivation differs from evidence.");
        return verified;
    }
}
