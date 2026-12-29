using System.Collections.Frozen;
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

    internal sealed record BoundaryDocument(string[] Kinds, IReadOnlyList<Run.Row> Baseline,
        ExtensionDocument[] Extended, CallDocument[] Calls, int Eligible, int Attempted,
        int Passed, int Violation, int Incomplete, int Ineffective, int Exposed, OmittedDocument Omitted);

    internal sealed record ExtensionDocument(int After, IReadOnlyList<Run.Row> Rows);

    internal sealed record CallDocument(int After, string Operation, string Agent, int Invocation, string Capability,
        bool Committed, bool Concurrent, string[] Offers);

    internal sealed record OmittedDocument(int Incompatible, int Superset, int Varied, int Budget, int Stopped, int Size);

    [GeneratedRegex(@"\A(?:(check|missing|miss|unexposed)-([1-9][0-9]?)|unhandled|aborted|deadline|infrastructure)\z")]
    private static partial Regex IssuePattern();

    // Whether an arm of a candidate with that many checks and rules can show the issue: check-N and missing-N name a
    // check, miss-N and unexposed-N a rule (#62).
    private static bool IsIssue(string? issue, int checks, int rules)
    {
        if (issue is null || IssuePattern().Match(issue) is not { Success: true } m) return false;
        if (!m.Groups[1].Success) return true;
        int bound = m.Groups[1].Value is "check" or "missing" ? checks : rules;
        return int.Parse(m.Groups[2].Value, System.Globalization.CultureInfo.InvariantCulture) <= bound;
    }

    private static readonly string[] Verdicts = ["passed", "violation", "incomplete"];

    private static readonly string[] CandidateVerdicts = [.. Verdicts, "ineffective"];

    /// <summary>
    /// Verifies an <see cref="Experiment.V3"/> <c>explore.json</c> and returns its exploration. Each candidate's
    /// evidence must be a valid trace of its faults and agree with its verdict, treatments and exposures. The search is
    /// then replayed from the listed calls and the candidates' verdicts: the candidates must be the fault sets it
    /// proposes, in that order, and the boundary, completeness, verdict and findings must be the ones it derives. The
    /// calls each frontier lists must be those its arms made, with the gathers and commits their events show: the
    /// definition's controls for the first, an extended candidate's treatments (its evidence and its later trials) for
    /// the others. Only the registered kinds and the offers at each call are taken as the host declared them.
    /// </summary>
    /// <exception cref="FormatException">The document is not one the search could have written.</exception>
    public static Exploration Parse(ReadOnlySpan<byte> utf8)
    {
        if (utf8.Length > ByteLimit) throw new FormatException("Exploration exceeds 96 MiB.");
        // Every object of a valid exploration takes at least 32 bytes; arrays are a few per candidate, one per searched
        // call and two per row, which takes more than 64 bytes. Reject anything denser before decoding.
        if (utf8.Count((byte)'{') > utf8.Length / 32 + 64
            || utf8.Count((byte)'[') > 8 * MaxBudget + 128 + utf8.Length / 32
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
        if (plan.Sampling == "independent") throw new FormatException(Exploration.Sampled);
        if (plan.Profile is not null) throw new FormatException(Exploration.Profiled);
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
        if (doc.Boundary.Baseline.Count > 200 || doc.Boundary.Baseline.Any(r => r is null))
            throw new FormatException("Invalid baseline.");
        IReadOnlyList<Result> baseline = doc.Boundary.Baseline.Count == 0 ? [] : Run.FromRecord(new Run.Record(
            Experiment.V3, plan.Name, plan.Target, doc.Variant, doc.Boundary.Baseline, plan.Definition(redact: true),
            JsonElement.Parse("{}")), controls: true).Results;
        var controls = baseline.Where(r => r.Arm == "control").ToArray();
        string control = controls.Any(r => r.Outcome == "Failed") ? "violation"
            : controls.Length == plan.Trials && controls.All(r => r.Outcome == "Passed") ? "passed" : "incomplete";
        if (doc.Control != control) throw new FormatException("The baseline must show the control's verdict.");
        if (doc.Candidates.Length > doc.Budget) throw new FormatException("More candidates than the budget.");
        var custom = kinds.ToHashSet(StringComparer.Ordinal);
        var candidates = doc.Candidates.Select(c => ReadCandidate(c, doc, plan, custom)).ToArray();

        bool Extends(int n) => n == 0 ? control == "passed"
            : n <= candidates.Length && candidates[n - 1].Verdict == "passed" && candidates[n - 1].Faults.Count < doc.Depth;

        if (doc.Boundary.Extended.Length > doc.Budget) throw new FormatException("More extensions than the budget.");
        var extended = doc.Boundary.Extended.Select(x => ReadExtension(x, doc, plan, candidates, custom, Extends))
            .ToArray();
        if (!extended.Select(x => x.After).SequenceEqual(Enumerable.Range(1, candidates.Length)
                .Where(n => plan.Trials > 1 && Extends(n))))
            throw new FormatException("The boundary holds the later trials of each candidate it extended, in order.");
        var later = extended.ToDictionary(x => x.After, x => x.Rows);
        int listed = (doc.Budget + 1) * plan.MaxCalls;
        // Each frontier's arms (a trial each) make at most max_calls calls apiece, and only those of the control and the
        // candidates extended over several trials can vary (#62).
        if (doc.Boundary.Calls.Length > listed
            || doc.Varied.Length > (long)(1 + extended.Length) * plan.Trials * plan.MaxCalls)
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
        // The runtime refuses replace off a read and response_loss off a write, a committed check names a write, and
        // only a write commits or leaves its effect unknown, so the faults, the checks and the evidence decide the
        // capability of the operations they name.
        var observed = baseline.Concat(candidates.SelectMany(c => c.Evidence)).Concat(extended.SelectMany(x => x.Rows));
        var namedFaults = plan.Faults.Concat(candidates.SelectMany(c => c.Faults)).ToArray();
        var writes = observed.SelectMany(r => r.Events).Where(e => e.Kind is "commit" or "unknown")
            .Select(e => e.Name).ToHashSet(StringComparer.Ordinal);
        writes.UnionWith(namedFaults.Where(f => f.Kind == "response_loss").Select(f => f.Operation));
        writes.UnionWith(plan.Checks.Where(c => c.Kind == "committed").Select(c => c.Operation!));
        var reads = namedFaults.Where(f => f.Kind == "replace").Select(f => f.Operation).ToHashSet(StringComparer.Ordinal);
        foreach (var call in calls)
        {
            var known = writes.Contains(call.Operation) ? OperationKind.Write
                : reads.Contains(call.Operation) ? OperationKind.Read : call.Capability;
            if (known != call.Capability)
                throw new FormatException("A call's capability must be the one its evidence shows.");
        }

        int[] afters = [.. calls.Select(c => c.After)];
        int[] variedAfters = [.. doc.Varied.Select(v => v.After)];
        if (!afters.SequenceEqual(afters.Order()) || !variedAfters.SequenceEqual(variedAfters.Order())
            || !afters.Concat(variedAfters).Distinct().All(Extends))
            throw new FormatException("Calls are listed after the control or a candidate that could extend, in order.");
        var sites = calls.GroupBy(c => c.After).ToDictionary(g => g.Key, g => g.ToArray());
        var others = doc.Varied.GroupBy(v => v.After).ToDictionary(g => g.Key, g => g.ToArray());
        // Rebuild each frontier from the arms that made it: the definition's controls for the first, a candidate's
        // treatments for the others. Their events show which calls committed and which were in a gather; only the
        // offers, which no record shows, come from the listed calls.
        for (int n = 0; n <= candidates.Length; n++)
        {
            if (!Extends(n)) continue;
            Result[] rows = n == 0 ? controls
                : [.. candidates[n - 1].Evidence.Concat(later.GetValueOrDefault(n, [])).Where(r => r.Arm == "treatment")];
            var listedSites = sites.GetValueOrDefault(n, []);
            var offers = new Dictionary<(string, string, int), IReadOnlyList<string>>();
            foreach (var c in listedSites) offers.TryAdd((c.Operation, c.Agent, c.Invocation), c.Offers);
            var operations = new Dictionary<string, OperationKind>(StringComparer.Ordinal);
            foreach (var e in rows.SelectMany(r => r.Events))
                if (e.Kind == "call") operations[e.Name] = capabilities.GetValueOrDefault(e.Name, OperationKind.Call);
            var (every, some) = Runner.Sites([.. rows.Select(r => new Runner.Arm(r, Shown(r, offers)))], operations);
            if (!every.Select(s => SiteKey(n, s.Operation, s.Agent, s.Invocation, s.Capability, s.Committed,
                    s.Concurrent, s.Offers.Order(StringComparer.Ordinal)))
                .SequenceEqual(listedSites.Select(c => SiteKey(c.After, c.Operation, c.Agent, c.Invocation, c.Capability,
                    c.Committed, c.Concurrent, c.Offers)))
                || !some.Select(s => new VariedCall(n, s.Site.Operation, s.Site.Agent, s.Site.Invocation, s.Trials))
                    .SequenceEqual(others.GetValueOrDefault(n, [])))
                throw new FormatException(n == 0 ? "The calls listed after the control must be the ones it made."
                    : $"The calls listed after candidate {n} must be the ones its arms made.");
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
        // A stop and the size of the record end a search alike; the document says which (#62).
        bool sized = !over && doc.Boundary.Omitted is { Size: > 0 };
        var exploration = new Exploration(plan, doc.Variant, doc.Depth, doc.Budget, doc.Control,
            Array.AsReadOnly(candidates), doc.Control == "passed" && pending == 0, Array.AsReadOnly(doc.Varied))
        {
            Boundary = Runner.BoundaryOf(kinds, baseline, extended, calls, candidates, search, doc.Varied.Length,
                over ? pending : 0, over || sized ? 0 : pending, sized ? pending : 0),
        };
        if (!JsonElement.DeepEquals(root, JsonElement.Parse(exploration.ToJson())))
            throw new FormatException(
                "The exploration's boundary, completeness, verdict or findings differ from what its candidates show.");
        return exploration;
    }

    // What a v3alpha1 row shows about each of its calls, by seq: whether it was in a gather (TraceEvent.Gather) and
    // whether it committed (the Call of a commit event). The offers at the k-th invocation of an operation by an agent
    // are the host's declaration.
    private static Dictionary<int, CallFacts> Shown(Result row,
        Dictionary<(string, string, int), IReadOnlyList<string>> offers)
    {
        var commits = row.Events.Where(e => e.Kind == "commit").Select(e => e.Call).ToHashSet();
        var counts = new Dictionary<(string, string), int>();
        var facts = new Dictionary<int, CallFacts>();
        foreach (var e in row.Events)
        {
            if (e.Kind != "call") continue;
            int n = counts[(e.Name, e.Agent)] = counts.GetValueOrDefault((e.Name, e.Agent)) + 1;
            var offered = offers.TryGetValue((e.Name, e.Agent, n), out var kinds) ? kinds : [];
            facts[e.Seq] = new CallFacts(e.Gather == true, offered.ToFrozenSet(StringComparer.Ordinal))
            {
                Committed = commits.Contains(e.Seq),
            };
        }
        return facts;
    }

    private static string SiteKey(int after, string operation, string agent, int invocation, OperationKind capability,
        bool committed, bool concurrent, IEnumerable<string> offers) =>
        $"{after} {operation} {agent} {invocation} {capability} {committed} {concurrent} {string.Join(' ', offers)}";

    private static Extension ReadExtension(ExtensionDocument? x, Document doc, Experiment plan, Candidate[] candidates,
        HashSet<string> custom, Func<int, bool> extends)
    {
        if (x is null || x.After is < 1 or > MaxBudget || plan.Trials == 1 || !extends(x.After))
            throw new FormatException("Only a candidate the search extended has later trials.");
        var candidate = candidates[x.After - 1];
        if (x.Rows.Count > 2 * (plan.Trials - 1) || x.Rows.Any(r => r is null || r.Trial < 2 || r.Trial > plan.Trials))
            throw new FormatException("Invalid later trials.");
        var design = plan.Derive(candidate.Faults, custom, trials: plan.Trials - 1);
        var record = Run.FromRecord(new Run.Record(Experiment.V3, plan.Name, plan.Target, doc.Variant,
            [.. x.Rows.Select(r => r with { Trial = r.Trial - 1 })], design.Definition(redact: true),
            JsonElement.Parse("{}")));
        var rows = record.Results.Select(r => r with { Trial = r.Trial + 1 }).ToArray().AsReadOnly();
        if (rows.Any(r => r.Outcome != "Passed"))
            throw new FormatException("A candidate that passed passed in every trial.");
        // The document now holds every arm of the candidate, so its exposures are what those arms show.
        var arms = candidate.Evidence.Concat(rows).ToArray();
        int size = candidate.Faults.Count;
        if (!Runner.Exposures(arms, size).SequenceEqual(candidate.Exposures) || Runner.Exposed(arms, size) != candidate.Exposed)
            throw new FormatException("A candidate's exposures must be the ones its arms show.");
        return new Extension(x.After, rows);
    }

    private static Candidate ReadCandidate(CandidateDocument? c, Document doc, Experiment plan, HashSet<string> custom)
    {
        if (c is null) throw new FormatException("Invalid candidate.");
        if (c.Faults.Length < 1 || c.Faults.Length > doc.Depth) throw new FormatException("Invalid candidate faults.");
        var design = JsonNode.Parse(doc.Design.GetRawText())!.AsObject();
        design["faults"] = new JsonArray([.. c.Faults.Select(f => JsonNode.Parse(f.GetRawText()))]);
        var faults = Experiment.ParseElement(JsonElement.Parse(design.ToJsonString()), custom).Faults;
        if (!CandidateVerdicts.Contains(c.Verdict)) throw new FormatException("Invalid candidate verdict.");
        int trials = plan.Trials;
        var t = c.Treatments ?? throw new FormatException("Invalid treatments.");
        // Each count is bounded before they are added, so no sum can wrap (#62).
        if (t.Passed is < 0 || t.Passed > trials || t.Failed is < 0 || t.Failed > trials || t.Missed is < 0
            || t.Missed > trials || t.Passed + t.Failed + t.Missed > trials
            || (c.Verdict == "violation") != (t.Failed > 0) || (c.Verdict == "passed") != (t.Passed == trials))
            throw new FormatException("A candidate's treatments must agree with its verdict.");
        if (c.Exposures.Length != faults.Count || c.Exposures.Any(x => x is null || x.Applied is < 0
            || x.Applied > trials || x.Ineffective is < 0 || x.Ineffective > trials || x.Unknown is < 0
            || x.Unknown > trials || x.Applied + x.Ineffective + x.Unknown > trials))
            throw new FormatException("A candidate states one exposure per fault.");
        if (c.Exposed < 0 || c.Exposed > c.Exposures.Min(x => x.Applied))
            throw new FormatException("Invalid exposed count.");
        // A treatment that passed or failed had every rule applied, and one that missed a rule did not (#62).
        if (t.Passed + t.Failed > c.Exposed || c.Exposed + t.Missed > trials)
            throw new FormatException(
                "A candidate's exposed treatments must include every one that passed or failed and none that missed.");
        if (c.Issues.Length > 128 || c.Issues.Any(i => !IsIssue(i, plan.Checks.Count, faults.Count))
            || c.Issues.Distinct(StringComparer.Ordinal).Count() != c.Issues.Length
            || (c.Issues.Length > 0) != (c.Verdict != "passed"))
            throw new FormatException("A candidate lists the issues of its arms that did not pass.");
        // Every treatment changed nothing exactly when every issue is a rule that never applied, every treatment
        // missed and no injection stayed unknown; a candidate is ineffective exactly then (#50).
        bool idle = c.Issues.Length > 0 && c.Issues.All(i => i.StartsWith("unexposed-", StringComparison.Ordinal))
            && t == new Treatments(0, 0, trials) && c.Exposures.All(x => x.Unknown == 0);
        if ((c.Verdict == "ineffective") != idle)
            throw new FormatException("A candidate is ineffective exactly when every treatment changed nothing.");
        if (c.Evidence.Count > 2 || c.Evidence.Any(r => r is null) || c.Evidence.Select(r => r.Trial).Distinct().Count() > 1)
            throw new FormatException("Evidence is the arms of one trial.");
        IReadOnlyList<Result> evidence = [];
        if (c.Evidence.Count > 0)
        {
            int trial = c.Evidence[0].Trial;
            if (trial < 1 || trial > trials) throw new FormatException("Invalid evidence trial.");
            var single = plan.Derive(faults, custom, trials: 1);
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
        bool unchanged = passing && evidence.All(r => r.Arm == "control" ? r.Outcome == "Passed" : Runner.Idle(r));
        if ((c.Verdict == "passed") != (passing && shown.Length == 0)
            || (c.Verdict == "violation") != evidence.Any(r => Runner.FailedTreatment(r, size, blockers))
            || (c.Verdict == "incomplete" && evidence.Count > 0 && shown.Length == 0)
            || (c.Verdict == "ineffective" && !unchanged)
            || !shown.All(c.Issues.Contains))
            throw new FormatException("A candidate's evidence must show its verdict.");
        // The issues are listed as the arms showed them, trial by trial, so the first trial's come first; with one
        // trial the evidence holds every arm and decides every count (#62).
        string[] first = [.. shown.Distinct(StringComparer.Ordinal)];
        if ((evidence.Count > 0 && evidence[0].Trial == 1 && !c.Issues.Take(first.Length).SequenceEqual(first))
            || (evidence.Count > 0 && trials == 1 && (!c.Issues.SequenceEqual(first)
                || t != new Treatments(treated.Count(r => r.Outcome == "Passed"),
                    treated.Count(r => Runner.FailedTreatment(r, size, blockers)), treated.Count(r => Runner.Missed(r, size)))
                || !Runner.Exposures(treated, size).SequenceEqual(c.Exposures)
                || Runner.Exposed(treated, size) != c.Exposed)))
            throw new FormatException("A candidate's counts and issues must be the ones its arms show.");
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
