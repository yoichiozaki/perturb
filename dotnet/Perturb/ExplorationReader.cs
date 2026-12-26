using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace Perturb;

public sealed partial record Exploration
{
    /// <summary>The largest <c>explore.json</c> <see cref="Parse"/> reads.</summary>
    public const int ByteLimit = Run.ByteLimit;

    internal sealed record Document(string ApiVersion, string Name, string Target, string Variant, int Depth,
        int Budget, string Control, bool Complete, string Verdict, CandidateDocument[] Candidates, int[] Findings,
        VariedCall[] Varied, BoundaryDocument Boundary, JsonElement Design);

    internal sealed record CandidateDocument(JsonElement[] Faults, string Verdict, Treatments Treatments,
        Exposure[] Exposures, int Exposed, string[] Issues, IReadOnlyList<Run.Row> Evidence);

    internal sealed record BoundaryDocument(string[] Kinds, IReadOnlyList<Run.Row> Baseline, CallDocument[] Calls,
        int Eligible, int Attempted,
        int Passed, int Violation, int Incomplete, int Exposed, OmittedDocument Omitted);

    internal sealed record CallDocument(int After, string Operation, string Agent, int Invocation, string Capability,
        bool Committed, bool Concurrent, string[] Offers);

    internal sealed record OmittedDocument(int Incompatible, int Superset, int Varied, int Budget, int Stopped);

    [GeneratedRegex(@"\A(?:(?:check|missing|miss|unexposed)-[1-9][0-9]*|unhandled|aborted|deadline|infrastructure)\z")]
    private static partial Regex IssuePattern();

    private static readonly string[] Verdicts = ["passed", "violation", "incomplete"];

    /// <summary>
    /// Verifies an <see cref="Experiment.V3"/> <c>explore.json</c> and returns its exploration. Each candidate's
    /// evidence must be a valid trace of its faults and agree with its verdict, treatments and exposures. The search is
    /// then replayed from the listed calls and the candidates' verdicts: the candidates must be the fault sets it
    /// proposes, in that order, and the boundary, completeness, verdict and findings must be the ones it derives. The
    /// calls each frontier lists must be those its evidence shows: the baseline's control for the first, a passing
    /// candidate's first treatment for the others.
    /// </summary>
    /// <exception cref="FormatException">The document is not one the search could have written.</exception>
    public static Exploration Parse(ReadOnlySpan<byte> utf8)
    {
        if (utf8.Length > ByteLimit) throw new FormatException("Exploration exceeds 96 MiB.");
        // Every object of a valid exploration takes at least 32 bytes; arrays are a few per candidate and one per
        // searched call. Reject anything denser before decoding.
        if (utf8.Count((byte)'{') > utf8.Length / 32 + 64
            || utf8.Count((byte)'[') > 8 * MaxBudget + 128 + utf8.Length / 128
            || utf8.Count((byte)',') > utf8.Length / 4 + 2 * MaxBudget + 64)
            throw new FormatException("Exploration has more entries than a valid one can have.");
        var root = JsonElement.Parse(utf8, new JsonDocumentOptions { MaxDepth = 16, AllowDuplicateProperties = false });
        if (root.ValueKind != JsonValueKind.Object || !root.TryGetProperty("apiVersion", out var version)
            || version.ValueKind != JsonValueKind.String || version.GetString() != Experiment.V3)
            throw new FormatException($"Only {Experiment.V3} explorations record a boundary a reader can verify.");
        Document doc;
        try
        {
            doc = root.Deserialize(Run.Json.Contract<Document>()) ?? throw new FormatException("Expected an exploration.");
        }
        catch (JsonException ex)
        {
            throw new FormatException($"Invalid exploration: {ex.Message}", ex);
        }

        if (doc.Design.ValueKind != JsonValueKind.Object || !doc.Design.TryGetProperty("faults", out var rules)
            || rules.ValueKind != JsonValueKind.Array || rules.GetArrayLength() is < 1 or > 16)
            throw new FormatException("Missing design.");
        var named = new HashSet<string>(StringComparer.Ordinal);
        foreach (var rule in rules.EnumerateArray())
            if (rule.ValueKind == JsonValueKind.Object)
            {
                if (!rule.TryGetProperty("kind", out var kind) || kind.ValueKind != JsonValueKind.String)
                    throw new FormatException("Invalid rule.");
                named.Add(Experiment.ValidateLabel(kind.GetString()!));
            }
        named.RemoveWhere(Experiment.IsBuiltIn);
        var plan = Experiment.ParseElement(doc.Design, named);
        if (plan.ApiVersion != Experiment.V3 || plan.Name != doc.Name || plan.Target != doc.Target
            || plan.Hypothesis != "redacted" || !JsonElement.DeepEquals(plan.Definition(), doc.Design))
            throw new FormatException("Exploration and design must match.");

        var kinds = doc.Boundary.Kinds;
        if (kinds.Length > 64 || kinds.Any(k => k is null)) throw new FormatException("Invalid registered kinds.");
        foreach (var kind in kinds) Experiment.ValidateLabel(kind);
        if (!kinds.SequenceEqual(kinds.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))
            || kinds.Any(Experiment.IsBuiltIn))
            throw new FormatException("Registered kinds are distinct custom kinds in ordinal order.");
        if (!named.IsSubsetOf(kinds)) throw new FormatException("The design names a kind that was not registered.");
        Experiment.ValidateLabel(doc.Variant);
        if (doc.Depth is < 1 or > MaxDepth || doc.Budget is < 1 or > MaxBudget || !Verdicts.Contains(doc.Control))
            throw new FormatException("Invalid search settings.");
        if (doc.Boundary.Baseline.Count > 2 || doc.Boundary.Baseline.Any(r => r is null || r.Trial != 1))
            throw new FormatException("The baseline holds the arms of the definition's first trial.");
        IReadOnlyList<Result> baseline = doc.Boundary.Baseline.Count == 0 ? [] : Run.FromRecord(new Run.Record(
            Experiment.V3, plan.Name, plan.Target, doc.Variant, doc.Boundary.Baseline,
            Experiment.Create(plan.Name, plan.Target, plan.Hypothesis, plan.Faults, plan.Checks, 1, plan.Seed,
                plan.MaxCalls, named, plan.DeadlineMs, plan.ApiVersion).Definition(redact: true),
            JsonElement.Parse("{}"))).Results;
        string? shown = baseline.Count > 0 ? baseline[0].Outcome : null;
        if ((doc.Control == "passed" && shown != "Passed") || (shown == "Failed" && doc.Control != "violation"))
            throw new FormatException("The baseline must agree with the control's verdict.");
        if (doc.Candidates.Length > doc.Budget) throw new FormatException("More candidates than the budget.");
        var custom = kinds.ToHashSet(StringComparer.Ordinal);
        var candidates = doc.Candidates.Select(c => ReadCandidate(c, doc, plan, custom)).ToArray();
        int listed = (doc.Budget + 1) * plan.MaxCalls;
        if (doc.Boundary.Calls.Length > listed || doc.Varied.Length > listed)
            throw new FormatException("More calls than the search can list.");
        var calls = doc.Boundary.Calls.Select(c => ReadCall(c, kinds, plan)).ToArray();
        foreach (var v in doc.Varied)
        {
            if (v is null || v.After is < 0 or > MaxBudget || v.Invocation < 1 || v.Invocation > plan.MaxCalls
                || v.Trials < 1 || v.Trials > plan.Trials - 1)
                throw new FormatException("Invalid varied call.");
            Experiment.ValidateLabel(v.Operation);
            Experiment.ValidateLabel(v.Agent);
        }
        var capabilities = new Dictionary<string, OperationKind>(StringComparer.Ordinal);
        foreach (var call in calls)
            if (!capabilities.TryAdd(call.Operation, call.Capability) && capabilities[call.Operation] != call.Capability)
                throw new FormatException("An operation has one capability.");
        // The runtime refuses replace off a read and response_loss off a write, and only a write commits or leaves its
        // effect unknown, so the faults and the evidence decide the capability of the operations they name.
        var observed = baseline.Concat(candidates.SelectMany(c => c.Evidence));
        var namedFaults = plan.Faults.Concat(candidates.SelectMany(c => c.Faults)).ToArray();
        var writes = observed.SelectMany(r => r.Events).Where(e => e.Kind is "commit" or "unknown")
            .Select(e => e.Name).ToHashSet(StringComparer.Ordinal);
        writes.UnionWith(namedFaults.Where(f => f.Kind == "response_loss").Select(f => f.Operation));
        var reads = namedFaults.Where(f => f.Kind == "replace").Select(f => f.Operation).ToHashSet(StringComparer.Ordinal);
        foreach (var call in calls)
        {
            var known = writes.Contains(call.Operation) ? OperationKind.Write
                : reads.Contains(call.Operation) ? OperationKind.Read : call.Capability;
            if (known != call.Capability)
                throw new FormatException("A call's capability must be the one its evidence shows.");
        }

        bool Extends(int n) => n == 0 ? doc.Control == "passed"
            : n <= candidates.Length && candidates[n - 1].Verdict == "passed" && candidates[n - 1].Faults.Count < doc.Depth;

        int[] afters = [.. calls.Select(c => c.After)];
        int[] variedAfters = [.. doc.Varied.Select(v => v.After)];
        if (!afters.SequenceEqual(afters.Order()) || !variedAfters.SequenceEqual(variedAfters.Order())
            || !afters.Concat(variedAfters).Distinct().All(Extends))
            throw new FormatException("Calls are listed after the control or a candidate that could extend, in order.");
        var sites = calls.GroupBy(c => c.After).ToDictionary(g => g.Key, g => g.ToArray());
        var others = doc.Varied.GroupBy(v => v.After).ToDictionary(g => g.Key, g => g.ToArray());
        for (int n = 0; n <= candidates.Length; n++)
        {
            var every = sites.GetValueOrDefault(n, []).Select(c => (c.Operation, c.Agent, c.Invocation)).ToArray();
            var some = others.GetValueOrDefault(n, []).Select(v => (v.Operation, v.Agent, v.Invocation)).ToArray();
            if (every.Concat(some).Distinct().Count() != every.Length + some.Length)
                throw new FormatException("A call is listed once after each candidate.");
            if (!Extends(n)) continue;
            var row = n == 0 ? baseline[0] : candidates[n - 1].Evidence.Single(r => r.Arm == "treatment");
            var made = AfterLast(row);
            var commits = row.Events.Where(e => e.Kind == "commit").Select(e => e.Call).ToHashSet();
            var expected = every.ToHashSet();
            var allowed = every.Concat(some).ToHashSet();
            // With one trial the evidence holds every arm of the frontier, so it decides whether a site committed in
            // every arm.
            bool whole = plan.Trials == 1;
            if (!made.Keys.Where(expected.Contains).SequenceEqual(every) || !made.Keys.All(allowed.Contains)
                || sites.GetValueOrDefault(n, []).Any(c => (c.Committed || whole)
                    && c.Committed != commits.Contains(made[(c.Operation, c.Agent, c.Invocation)])))
                throw new FormatException(n == 0 ? "The calls listed after the control must be the ones it made."
                    : $"The calls listed after candidate {n} must be the ones its evidence made.");
        }

        var search = new Runner.Search(Runner.Effects(plan, kinds));
        void Frontier(int n, Fault[] prefix)
        {
            if (sites.TryGetValue(n, out var listedSites))
                search.Add(prefix, [.. listedSites.Select(c => new Runner.Site(c.Operation, c.Agent, c.Invocation,
                    c.Capability, c.Committed, c.Concurrent, c.Offers.ToHashSet(StringComparer.Ordinal)))]);
        }
        if (doc.Control == "passed") Frontier(0, []);
        int ran = 0, pending = 0;
        while (search.Next() is { } proposal)
        {
            if (ran == candidates.Length)
            {
                pending = search.Drain(proposal);
                break;
            }
            var candidate = candidates[ran];
            if (!candidate.Faults.SequenceEqual(proposal))
                throw new FormatException($"Candidate {ran + 1} is not the fault set the search proposes next.");
            search.Ran(proposal, candidate.Verdict);
            ran++;
            if (Extends(ran)) Frontier(ran, proposal);
        }
        if (ran != candidates.Length) throw new FormatException($"The search proposes no candidate {ran + 1}.");
        bool over = candidates.Length >= doc.Budget;
        var exploration = new Exploration(plan, doc.Variant, doc.Depth, doc.Budget, doc.Control,
            Array.AsReadOnly(candidates), doc.Control == "passed" && pending == 0, Array.AsReadOnly(doc.Varied))
        {
            Boundary = Runner.BoundaryOf(kinds, baseline, calls, candidates, search, doc.Varied.Length,
                over ? pending : 0, over ? 0 : pending),
        };
        if (!JsonElement.DeepEquals(root, JsonElement.Parse(exploration.ToJson())))
            throw new FormatException(
                "The exploration's boundary, completeness, verdict or findings differ from what its candidates show.");
        return exploration;
    }

    // The calls a row made after its last injection, as (operation, agent, invocation), with the call's seq.
    private static Dictionary<(string, string, int), int> AfterLast(Result row)
    {
        int last = row.Events.Where(e => e.Kind == "inject").Select(e => e.Seq).DefaultIfEmpty(0).Max();
        var counts = new Dictionary<(string, string), int>();
        var made = new Dictionary<(string, string, int), int>();
        foreach (var e in row.Events)
        {
            if (e.Kind != "call") continue;
            int n = counts[(e.Name, e.Agent)] = counts.GetValueOrDefault((e.Name, e.Agent)) + 1;
            if (e.Seq > last) made[(e.Name, e.Agent, n)] = e.Seq;
        }
        return made;
    }

    private static Candidate ReadCandidate(CandidateDocument? c, Document doc, Experiment plan, HashSet<string> custom)
    {
        if (c is null) throw new FormatException("Invalid candidate.");
        if (c.Faults.Length < 1 || c.Faults.Length > doc.Depth) throw new FormatException("Invalid candidate faults.");
        var design = JsonNode.Parse(doc.Design.GetRawText())!.AsObject();
        design["faults"] = new JsonArray([.. c.Faults.Select(f => JsonNode.Parse(f.GetRawText()))]);
        var faults = Experiment.ParseElement(JsonElement.Parse(design.ToJsonString()), custom).Faults;
        if (!Verdicts.Contains(c.Verdict)) throw new FormatException("Invalid candidate verdict.");
        int trials = plan.Trials;
        var t = c.Treatments ?? throw new FormatException("Invalid treatments.");
        if (t.Passed < 0 || t.Failed < 0 || t.Missed < 0 || t.Passed + t.Failed + t.Missed > trials
            || (c.Verdict == "violation") != (t.Failed > 0) || (c.Verdict == "passed") != (t.Passed == trials))
            throw new FormatException("A candidate's treatments must agree with its verdict.");
        if (c.Exposures.Length != faults.Count || c.Exposures.Any(x => x is null || x.Applied < 0 || x.Ineffective < 0
            || x.Unknown < 0 || x.Applied + x.Ineffective + x.Unknown > trials))
            throw new FormatException("A candidate states one exposure per fault.");
        if (c.Exposed < 0 || c.Exposed > c.Exposures.Min(x => x.Applied))
            throw new FormatException("Invalid exposed count.");
        if (c.Issues.Length > 128 || c.Issues.Any(i => i is null || !IssuePattern().IsMatch(i))
            || c.Issues.Distinct(StringComparer.Ordinal).Count() != c.Issues.Length
            || (c.Issues.Length > 0) != (c.Verdict != "passed"))
            throw new FormatException("A candidate lists the issues of its arms that did not pass.");
        if (c.Evidence.Count > 2 || c.Evidence.Any(r => r is null) || c.Evidence.Select(r => r.Trial).Distinct().Count() > 1)
            throw new FormatException("Evidence is the arms of one trial.");
        IReadOnlyList<Result> evidence = [];
        if (c.Evidence.Count > 0)
        {
            int trial = c.Evidence[0].Trial;
            if (trial < 1 || trial > trials) throw new FormatException("Invalid evidence trial.");
            var single = Experiment.Create(plan.Name, plan.Target, plan.Hypothesis, faults, plan.Checks, 1, plan.Seed,
                plan.MaxCalls, custom, plan.DeadlineMs, plan.ApiVersion);
            var record = Run.FromRecord(new Run.Record(Experiment.V3, plan.Name, plan.Target, doc.Variant,
                [.. c.Evidence.Select(r => r with { Trial = 1 })], single.Definition(redact: true),
                JsonElement.Parse("{}")));
            evidence = record.Results.Select(r => r with { Trial = trial }).ToArray().AsReadOnly();
        }
        int size = faults.Count;
        var blockers = Runner.Blockers(plan);
        var treated = evidence.Where(r => r.Arm == "treatment").ToArray();
        var shown = evidence.Where(r => r.Outcome != "Passed").SelectMany(r => r.Issues).ToArray();
        bool passing = evidence.Count > 0 && evidence[0].Trial == 1 && treated.Length == 1;
        if ((c.Verdict == "passed") != (passing && shown.Length == 0)
            || (c.Verdict == "violation") != evidence.Any(r => Runner.FailedTreatment(r, size, blockers))
            || (c.Verdict == "incomplete" && evidence.Count > 0 && shown.Length == 0)
            || !shown.All(c.Issues.Contains))
            throw new FormatException("A candidate's evidence must show its verdict.");
        foreach (var row in treated)
            for (int rule = 1; rule <= size; rule++)
            {
                var x = c.Exposures[rule - 1];
                var injected = row.Events.Where(e => e.Kind == "inject" && e.Rule == rule).ToArray();
                if (injected.Count(e => e.Exposure == "applied") > x.Applied
                    || injected.Count(e => e.Exposure == "ineffective") > x.Ineffective
                    || injected.Count(e => e.Exposure == "unknown") > x.Unknown)
                    throw new FormatException("A candidate's exposures must cover its evidence.");
            }
        if (Runner.Exposed(treated, size) > c.Exposed)
            throw new FormatException("A candidate's exposures must cover its evidence.");
        return new Candidate(faults, c.Verdict, Array.AsReadOnly(c.Issues), evidence, t)
        {
            Exposures = Array.AsReadOnly(c.Exposures),
            Exposed = c.Exposed,
        };
    }

    private static SearchedCall ReadCall(CallDocument? c, string[] kinds, Experiment plan)
    {
        if (c is null || c.Offers.Length > kinds.Length || c.Offers.Any(k => k is null))
            throw new FormatException("Invalid searched call.");
        foreach (var kind in c.Offers) Experiment.ValidateLabel(kind);
        if (!c.Offers.SequenceEqual(c.Offers.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))
            || !c.Offers.All(kinds.Contains))
            throw new FormatException("A call offers registered kinds, in ordinal order.");
        var capability = c.Capability switch
        {
            "read" => OperationKind.Read,
            "write" => OperationKind.Write,
            "call" => OperationKind.Call,
            _ => throw new FormatException("Invalid capability."),
        };
        if (c.Committed && capability != OperationKind.Write) throw new FormatException("Only a write commits.");
        if (c.After is < 0 or > MaxBudget || c.Invocation < 1 || c.Invocation > plan.MaxCalls)
            throw new FormatException("Invalid searched call.");
        return new SearchedCall(c.After, Experiment.ValidateLabel(c.Operation), Experiment.ValidateLabel(c.Agent),
            c.Invocation, capability, c.Committed, c.Concurrent, Array.AsReadOnly(c.Offers));
    }
}
