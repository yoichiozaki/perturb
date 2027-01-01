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
        VariedCall[] Varied, BoundaryDocument Boundary, JsonElement Design, JsonElement Registered,
        JsonElement Manifest, int? Work = null, string? Halt = null, int? StoppedAt = null);

    internal sealed record CandidateDocument(JsonElement[] Faults, string Verdict, Treatments Treatments,
        Exposure[] Exposures, int Exposed, string[] Issues, IReadOnlyList<Run.Row> Evidence);

    internal sealed record BoundaryDocument(IReadOnlyList<Run.Row> Baseline,
        ExtensionDocument[] Extended, CallDocument[] Calls, string[] Alone, int Eligible, int Attempted,
        int Passed, int Violation, int Incomplete, int Ineffective, int Exposed, OmittedDocument Omitted);

    internal sealed record ExtensionDocument(int After, IReadOnlyList<Run.Row> Rows);

    internal sealed record CallDocument(int After, string Operation, string Agent, int Invocation, int Ordinal,
        string Capability, bool Committed, bool Concurrent, string[] Offers, string? Phase = null);

    internal sealed record OmittedDocument(int Incompatible, int Superset, int Varied, int Alone, int Budget, int Stopped,
        int Size);

    [GeneratedRegex(@"\A(?:(check|missing|miss|unexposed)-([1-9][0-9]?)|unhandled|aborted|deadline|infrastructure|exhausted)\z")]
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
    /// the others. Only the registrations and the offers at each call are taken as the host declared them; the design,
    /// every row and every listed call must fit the registrations (ADR 0052).
    /// </summary>
    /// <exception cref="FormatException">The document is not one the search could have written.</exception>
    public static Exploration Parse(ReadOnlySpan<byte> utf8)
    {
        if (utf8.Length > ByteLimit) throw new FormatException("Exploration exceeds 128 MiB.");
        // Every object of a valid exploration takes at least 32 bytes; arrays are a few per candidate, one per searched
        // call and two per row, which takes more than 64 bytes. Reject anything denser before decoding.
        if (utf8.Count((byte)'{') > utf8.Length / 32 + 64
            || utf8.Count((byte)'[') > 8 * MaxBudget + 128 + utf8.Length / 32
            || utf8.Count((byte)',') > utf8.Length / 4 + 2 * MaxBudget + 64)
            throw new FormatException("Exploration has more entries than a valid one can have.");
        var root = JsonElement.Parse(utf8, new JsonDocumentOptions { MaxDepth = 16, AllowDuplicateProperties = false });
        string? version = root.ValueKind == JsonValueKind.Object && root.TryGetProperty("apiVersion", out var stated)
            && stated.ValueKind == JsonValueKind.String ? stated.GetString() : null;
        if (version == Experiment.Preview) throw new FormatException(Experiment.PreviewEvidence);
        if (version != Experiment.V3)
            throw new FormatException($"Only {Experiment.V3} explorations record a boundary a reader can verify.");
        if (root.TryGetProperty("work", out var work)
            && (work.ValueKind != JsonValueKind.Number || !work.TryGetInt32(out int w) || w is < 1 or > MaxWork))
            throw new FormatException(WorkError);
        if ((root.TryGetProperty("halt", out var reason) && reason.ValueKind != JsonValueKind.String)
            || (root.TryGetProperty("stoppedAt", out var cursor) && (cursor.ValueKind != JsonValueKind.Number
                || !cursor.TryGetInt32(out int at) || at is < 1 or > 999_999_999)))
            throw new FormatException(HaltError);
        Document doc;
        try
        {
            doc = root.Deserialize(Run.Json.Contract<Document>()) ?? throw new FormatException("Expected an exploration.");
        }
        catch (JsonException ex)
        {
            throw new FormatException($"Invalid exploration: {ex.Message}", ex);
        }

        var registered = Perturb.Registered.Read(doc.Registered);
        string[] kinds = [.. registered.Kinds.Keys];
        if (doc.Design.ValueKind != JsonValueKind.Object) throw new FormatException("Missing design.");
        var plan = Experiment.ParseElement(doc.Design, kinds.ToHashSet(StringComparer.Ordinal));
        if (plan.Sampling == "independent") throw new FormatException(Exploration.Sampled);
        if (plan.Profile is not null) throw new FormatException(Exploration.Profiled);
        if (plan.ApiVersion != Experiment.V3 || plan.Name != doc.Name || plan.Target != doc.Target
            || plan.Hypothesis != "redacted" || !JsonElement.DeepEquals(plan.Definition(), doc.Design))
            throw new FormatException("Exploration and design must match.");
        registered.Fits(plan);
        var manifest = Run.ReadManifest(doc.Manifest);
        Experiment.ValidateLabel(doc.Variant);
        if (doc.Depth is < 1 or > MaxDepth || doc.Budget is < 1 or > MaxBudget || !Verdicts.Contains(doc.Control))
            throw new FormatException("Invalid search settings.");
        if (doc.Boundary.Baseline.Count > 200 || doc.Boundary.Baseline.Any(r => r is null))
            throw new FormatException("Invalid baseline.");
        IReadOnlyList<Result> baseline = doc.Boundary.Baseline.Count == 0 ? [] : Run.FromRecord(new Run.Record(
            Experiment.V3, plan.Name, plan.Target, doc.Variant, doc.Boundary.Baseline, plan.Definition(redact: true),
            JsonElement.Parse("{}")), controls: true, registered).Results;
        var controls = baseline.Where(r => r.Arm == "control").ToArray();
        string control = controls.Any(r => r.Outcome == "Failed") ? "violation"
            : controls.Length == plan.Trials && controls.All(r => r.Outcome == "Passed") ? "passed" : "incomplete";
        if (doc.Control != control) throw new FormatException("The baseline must show the control's verdict.");
        if (doc.Candidates.Length > doc.Budget) throw new FormatException("More candidates than the budget.");
        var custom = kinds.ToHashSet(StringComparer.Ordinal);
        var candidates = doc.Candidates.Select(c => ReadCandidate(c, doc, plan, custom, registered)).ToArray();
        string[] alone = doc.Boundary.Alone;
        if (alone.Length > registered.Operations.Count || alone.Any(a => a is null))
            throw new FormatException("Invalid operations tried alone.");
        foreach (var operation in alone) Experiment.ValidateLabel(operation);
        if (!alone.SequenceEqual(alone.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))
            || !alone.All(registered.Operations.ContainsKey))
            throw new FormatException(
                "The operations a search tries alone are registered ones, each once, in ordinal order.");
        var single = alone.ToHashSet(StringComparer.Ordinal);

        bool Extends(int n) => n == 0 ? control == "passed"
            : n <= candidates.Length && candidates[n - 1].Verdict == "passed" && candidates[n - 1].Faults.Count < doc.Depth
                && !candidates[n - 1].Faults.Any(f => Runner.Lone(f, plan, single));

        if (doc.Boundary.Extended.Length > doc.Budget) throw new FormatException("More extensions than the budget.");
        var extended = doc.Boundary.Extended
            .Select(x => ReadExtension(x, doc, plan, candidates, custom, Extends, registered)).ToArray();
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
        var calls = doc.Boundary.Calls.Select(c => ReadCall(c, registered, plan)).ToArray();
        foreach (var v in doc.Varied)
        {
            if (v is null || v.After is < 0 or > MaxBudget || v.Invocation < 1 || v.Invocation > plan.MaxCalls
                || v.Trials < 1 || v.Trials > plan.Trials - 1)
                throw new FormatException("Invalid varied call.");
            Experiment.ValidateLabel(v.Operation);
            Experiment.ValidateLabel(v.Agent);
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
            var (every, some) = Runner.Sites([.. rows.Select(r => new Runner.Arm(r, Shown(r, offers)))],
                registered.Operations, registered.Kinds, plan.Timed);
            if (!every.Select(s => SiteKey(n, s.Operation, s.Agent, s.Invocation, s.Ordinal, s.Capability, s.Committed,
                    s.Concurrent, s.Offers.Order(StringComparer.Ordinal), s.Phase))
                .SequenceEqual(listedSites.Select(c => SiteKey(c.After, c.Operation, c.Agent, c.Invocation, c.Ordinal,
                    c.Capability, c.Committed, c.Concurrent, c.Offers, c.Phase)))
                || !some.Select(s => new VariedCall(n, s.Site.Operation, s.Site.Agent, s.Site.Invocation, s.Trials))
                    .SequenceEqual(others.GetValueOrDefault(n, [])))
                throw new FormatException(n == 0 ? "The calls listed after the control must be the ones it made."
                    : $"The calls listed after candidate {n} must be the ones its arms made.");
        }

        var search = new Runner.Search(Runner.Effects(plan, kinds, registered.Kinds), single, doc.Work);
        void Frontier(int n, Fault[] prefix)
        {
            if (sites.TryGetValue(n, out var listedSites))
                search.Add(prefix, [.. listedSites.Select(c => new Runner.Site(c.Operation, c.Agent, c.Invocation,
                    c.Capability, c.Committed, c.Concurrent, c.Offers.ToHashSet(StringComparer.Ordinal), c.Ordinal,
                    c.Phase))]);
        }
        if (doc.Control == "passed") Frontier(0, []);
        for (int ran = 0; ran < candidates.Length; ran++)
        {
            var proposal = search.Next() ?? throw new FormatException(search.Cut is not null ? HaltError
                : $"The search proposes no candidate {ran + 1}.");
            var candidate = candidates[ran];
            if (!candidate.Faults.SequenceEqual(proposal))
                throw new FormatException($"Candidate {ran + 1} is not the fault set the search proposes next.");
            search.Ran(proposal, candidate.Verdict);
            if (Extends(ran + 1)) Frontier(ran + 1, proposal);
        }
        if (doc.StoppedAt < search.Examined || doc.StoppedAt >= doc.Work) throw new FormatException(HaltError);
        int pending = search.Drain(stoppedAt: doc.StoppedAt);
        bool over = candidates.Length >= doc.Budget;
        // A stop and the size of the record end a search alike; the document says which (#62).
        bool sized = !over && doc.Boundary.Omitted is { Size: > 0 };
        string? halt = search.Halt(control, baseline, pending, over, sized);
        bool complete = control == "passed" && halt is null;
        if (doc.StoppedAt.HasValue != (search.Cut == "stop") || doc.Halt != halt || doc.Complete != complete)
            throw new FormatException(HaltError);
        var exploration = new Exploration(plan, doc.Variant, doc.Depth, doc.Budget, doc.Control,
            Array.AsReadOnly(candidates), complete, Array.AsReadOnly(doc.Varied))
        {
            Boundary = Runner.BoundaryOf(baseline, extended, calls, candidates, search, doc.Varied.Length,
                over ? pending : 0, over || sized ? 0 : pending, sized ? pending : 0, alone),
            Baseline = baseline,
            Registered = registered,
            Manifest = new System.Collections.ObjectModel.ReadOnlyDictionary<string, string>(manifest),
            Work = doc.Work,
            Halt = halt,
            StoppedAt = doc.StoppedAt,
            Examined = search.Examined,
        };
        if (!JsonElement.DeepEquals(root, JsonElement.Parse(exploration.ToJson())))
            throw new FormatException(search.Cut is not null ? HaltError :
                "The exploration's boundary, completeness, verdict or findings differ from what its candidates show.");
        return exploration;
    }

    // What a v3 row shows about each of its calls, by seq: whether it was in a gather (TraceEvent.Gather) and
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

    private static string SiteKey(int after, string operation, string agent, int invocation, int ordinal,
        OperationKind capability, bool committed, bool concurrent, IEnumerable<string> offers, FaultPhase? phase) =>
        $"{after} {operation} {agent} {invocation} {ordinal} {capability} {committed} {concurrent} {string.Join(' ', offers)} {phase}";

    private static Extension ReadExtension(ExtensionDocument? x, Document doc, Experiment plan, Candidate[] candidates,
        HashSet<string> custom, Func<int, bool> extends, Registered registered)
    {
        if (x is null || x.After is < 1 or > MaxBudget || plan.Trials == 1 || !extends(x.After))
            throw new FormatException("Only a candidate the search extended has later trials.");
        var candidate = candidates[x.After - 1];
        if (x.Rows.Count > 2 * (plan.Trials - 1) || x.Rows.Any(r => r is null || r.Trial < 2 || r.Trial > plan.Trials))
            throw new FormatException("Invalid later trials.");
        var design = plan.Derive(candidate.Faults, custom, trials: plan.Trials - 1);
        var record = Run.FromRecord(new Run.Record(Experiment.V3, plan.Name, plan.Target, doc.Variant,
            [.. x.Rows.Select(r => r with { Trial = r.Trial - 1 })], design.Definition(redact: true),
            JsonElement.Parse("{}")), given: registered);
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

    private static Candidate ReadCandidate(CandidateDocument? c, Document doc, Experiment plan, HashSet<string> custom,
        Registered registered)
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
        if (c.Issues.Length > 128 || c.Issues.Any(i => i == "diverged" ? plan.Script is null
                : !IsIssue(i, plan.Checks.Count, faults.Count))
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
                JsonElement.Parse("{}")), given: registered);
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
        {
            var exposures = Runner.ShownExposures(row);
            for (int rule = 1; rule <= size; rule++)
            {
                var x = c.Exposures[rule - 1];
                string? exposure = exposures.GetValueOrDefault(rule);
                if ((exposure == "applied" && x.Applied < 1) || (exposure == "ineffective" && x.Ineffective < 1)
                    || (exposure == "unknown" && x.Unknown < 1))
                    throw new FormatException("A candidate's exposures must cover its evidence.");
            }
        }
        if (Runner.Exposed(treated, size) > c.Exposed)
            throw new FormatException("A candidate's exposures must cover its evidence.");
        return new Candidate(faults, c.Verdict, Array.AsReadOnly(c.Issues), evidence, t)
        {
            Exposures = Array.AsReadOnly(c.Exposures),
            Exposed = c.Exposed,
        };
    }

    private static SearchedCall ReadCall(CallDocument? c, Registered registered, Experiment plan)
    {
        var kinds = registered.Kinds;
        if (c is null || c.Offers.Length > kinds.Count || c.Offers.Any(k => k is null))
            throw new FormatException("Invalid searched call.");
        foreach (var kind in c.Offers) Experiment.ValidateLabel(kind);
        if (!c.Offers.SequenceEqual(c.Offers.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))
            || !c.Offers.All(kinds.ContainsKey))
            throw new FormatException("A call offers registered kinds, in ordinal order.");
        var capability = c.Capability switch
        {
            "read" => OperationKind.Read,
            "write" => OperationKind.Write,
            "call" => OperationKind.Call,
            _ => throw new FormatException("Invalid capability."),
        };
        string operation = Experiment.ValidateLabel(c.Operation);
        if (!registered.Operations.TryGetValue(operation, out var stated) || stated != capability)
            throw new FormatException("A listed call has its operation's registered capability.");
        if (c.Committed && capability != OperationKind.Write) throw new FormatException("Only a write commits.");
        if (c.After is < 0 or > MaxBudget || c.Invocation < 1 || c.Invocation > plan.MaxCalls
            || c.Ordinal < 0 || c.Ordinal > plan.MaxCalls)
            throw new FormatException("Invalid searched call.");
        return new SearchedCall(c.After, operation, Experiment.ValidateLabel(c.Agent),
            c.Invocation, c.Ordinal, capability, c.Committed, c.Concurrent, Array.AsReadOnly(c.Offers))
        {
            // The phases after which a call can take another effect (ADR 0066).
            Phase = c.Phase switch
            {
                null => null,
                "admit" => FaultPhase.Admit,
                "dispatch" => FaultPhase.Dispatch,
                "response" => FaultPhase.Response,
                _ => throw new FormatException("Invalid phase."),
            },
        };
    }
}
