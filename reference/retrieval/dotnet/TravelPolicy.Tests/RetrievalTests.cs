using System.Collections.Concurrent;
using Perturb;
using Xunit;

namespace TravelPolicy.Tests;

/// <summary>
/// Perturb tests of the travel desk's assistant. Everything Perturb needs is in this project: the application in
/// TravelPolicy does not reference Perturb. The same cases as reference/retrieval/python/tests/test_retrieval.py, with
/// the same summaries.
/// </summary>
public sealed class RetrievalTests
{
    private static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["search"] = OperationKind.Read,
        ["archive"] = OperationKind.Read,
        ["registry"] = OperationKind.Read,
        ["reply"] = OperationKind.Write,
    };

    private static readonly Policy[] Policies = [Policy.Naive, Policy.Verified];

    // The definitions that every language runs, and the summaries all print.
    private static readonly string Experiments = Path.Combine(AppContext.BaseDirectory, "experiments");
    private static readonly string Expected = Path.Combine(AppContext.BaseDirectory, "expected");

    // Where the records are also written, for the command lines to replay and compare across the languages
    // (reference/retrieval/check.py).
    private static readonly string? Out = Environment.GetEnvironmentVariable("PERTURB_REFERENCE_OUT");

    /// <summary>
    /// The application's tools over the same library, each a Perturb operation. Inside each read the host reports the
    /// passages the assistant was given, and inside the reply the cap it stated, so every fact names the call that
    /// delivered or stated it.
    /// </summary>
    private sealed class Probed(Trial trial, Library library) : ITools
    {
        private readonly LibraryTools tools = new(library);

        private IReadOnlyList<Passage> Deliver(IReadOnlyList<Passage> passages)
        {
            foreach (var p in passages)
                trial.Observe(new Fact("delivered", Source: p.Source, Revision: p.Revision, Value: p.Cap));
            return passages;
        }

        // A replace fault on the archive returns what it holds while it lags.
        private IReadOnlyList<Passage> Lagging(string label) =>
            label == "expired" ? Deliver(library.Lagging())
                : throw new InvalidOperationException($"The label {label} is not an archive state");

        // A label cannot stand for search hits or for the registry's answer.
        private static T Unlabeled<T>(string label) =>
            throw new InvalidOperationException($"The label {label} is not a passage.");

        public Task<Hits> SearchAsync() =>
            trial.ReadAsync("search", async _ =>
            {
                var hits = await tools.SearchAsync();
                Deliver(hits.Passages);
                return hits;
            }, Unlabeled<Hits>, agent: "assistant");

        public Task<IReadOnlyList<Passage>> ArchiveAsync() =>
            trial.ReadAsync("archive", async _ => Deliver(await tools.ArchiveAsync()), Lagging, agent: "assistant");

        public Task<Passage> CurrentAsync(int source) =>
            trial.ReadAsync("registry", async _ =>
            {
                var passage = await tools.CurrentAsync(source);
                Deliver([passage]);
                return passage;
            }, Unlabeled<Passage>, agent: "assistant");

        public Task<int> ReplyAsync(Reply reply) =>
            trial.WriteAsync("reply", async _ =>
            {
                int before = library.Outbox.Count;
                int number = await tools.ReplyAsync(reply);
                foreach (var r in library.Outbox.Skip(before))
                    if (r.Cap is int cap)
                        trial.Observe(new Fact("answer", Source: r.Source, Revision: r.Revision, Value: cap));
                return new Receipt<int>(number, library.Outbox.Count > before);
            }, agent: "assistant");
    }

    /// <summary>The lane of the trial: the seed picks the first, and each later trial takes the next.</summary>
    private static string Lane(Trial trial) => Library.Lanes[(trial.Seed + trial.Number - 1) % Library.Lanes.Count];

    /// <summary>One question through the production assistant, on a fresh library in the trial's lane for every
    /// arm.</summary>
    private sealed class Retrieval(Policy policy) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            var library = Library.Seeded(Lane(trial));
            trial.Mark(library.Lane, agent: "desk");
            // The registry, the system of record, states what is in force.
            foreach (var p in library.InForce) trial.Observe(new Fact("current", Source: p.Source, Revision: p.Revision));
            var outcome = await Assistant.Create(new Probed(trial, library), policy).AnswerAsync();
            trial.Mark(outcome.Reply.Cap is null ? "abstained" : "answered", agent: "assistant");
            // A rebuilding index delivers the policy only now, after the reply.
            foreach (var p in library.Rebuild())
                trial.Observe(new Fact("delivered", Source: p.Source, Revision: p.Revision, Value: p.Cap));
            trial.Observe(new Fact("library"));
            var caps = library.Outbox.Where(r => r.Cap is not null).Select(r => r.Cap!.Value).ToList();
            return new Dictionary<string, int>
            {
                ["answers"] = caps.Count,
                ["cap"] = caps.Count > 0 ? caps[0] : 0,
                ["replies"] = library.Outbox.Count,
            };
        }
    }

    private static string Variant(Policy policy) => policy.ToString().ToLowerInvariant();

    private static Experiment Plan(string name) =>
        Experiment.Parse(File.ReadAllBytes(Path.Combine(Experiments, $"{name}.json")));

    private static Runner Runner(Policy policy)
    {
        var registry = new ScenarioRegistry();
        registry.Register("retrieval", Operations, _ => new Retrieval(policy));
        return new Runner(registry);
    }

    private static readonly ConcurrentDictionary<(string, Policy), Lazy<Task<Run>>> Runs = new();
    private static readonly ConcurrentDictionary<(string, Policy), Lazy<Task<Exploration>>> Explorations = new();

    // Each definition's run with each policy, once for every test.
    private static Task<Run> Ran(string name, Policy policy) => Runs.GetOrAdd((name, policy), _ => new(() =>
        Runner(policy).RunAsync(Plan(name), Variant(policy)))).Value;

    // Each definition's search with each policy, once for every test.
    private static Task<Exploration> Searched(string name, Policy policy) => Explorations.GetOrAdd((name, policy),
        _ => new(() => Runner(policy).ExploreAsync(Plan(name), Variant(policy)))).Value;

    /// <summary>
    /// The arm's facts, one per part: what was in force, what the assistant was given and what it stated, each with the
    /// call that did it.
    /// </summary>
    private static string Facts(Result row)
    {
        List<string> parts = [];
        foreach (var f in row.Facts)
        {
            if (f.Role == "library") continue;
            string text = $"{f.Role} policy {f.Source} revision {f.Revision}";
            if (f.Value != 0) text += $" cap {f.Value}";
            if (f.Call != 0) text += $" by {row.Events[f.Call - 1].Name} call {f.Call}";
            parts.Add(text);
        }
        return string.Join("; ", parts);
    }

    /// <summary>What every language prints for a run, word for word.</summary>
    private static string Summary(Run result)
    {
        List<string> lines = [$"{result.Name} {result.Variant}: {result.Verdict}"];
        foreach (var row in result.Results)
        {
            lines.Add($"  {Reports.Explain(row, result)}");
            if (row.Facts.Count > 0) lines.Add($"    facts: {Facts(row)}");
            var metrics = row.Metrics.Keys.Order(StringComparer.Ordinal).Select(k => $"{k} {row.Metrics[k]}");
            lines.Add($"    metrics: {string.Join(", ", metrics)}");
        }
        return string.Join("\n", lines) + "\n";
    }

    private static string Describe(Fault f) =>
        $"{f.Kind} on {f.Operation} #{f.Invocation}" + (f.Value is null ? "" : $" with {f.Value}");

    /// <summary>
    /// What every language prints for a search, word for word: the lane and decision of each control, the findings,
    /// what it searched and the calls it left out because only some trials made them.
    /// </summary>
    private static string SearchSummary(Exploration found)
    {
        var findings = found.Candidates.Where(c => c.Verdict == "violation").ToList();
        List<string> lines =
        [
            $"{found.Design.Name} {found.Variant}: {found.Verdict}; " +
            $"candidates {found.Candidates.Count}, findings {findings.Count}",
        ];
        foreach (var row in found.Baseline)
        {
            string marks = string.Join(" then ", row.Events.Where(e => e.Kind == "mark").Select(e => e.Name));
            string calls = string.Join(", ", row.Events.Where(e => e.Kind == "call").Select(e => e.Name));
            lines.Add($"  trial {row.Trial} control: {marks}: {calls}");
        }
        for (int n = 0; n < findings.Count; n++)
        {
            string faults = string.Join("; ", findings[n].Faults.Select(Describe));
            lines.Add($"  finding-{n + 1}: {faults}: {string.Join(" ", findings[n].Issues)}");
        }
        var b = found.Boundary!;
        lines.Add($"  searched {b.Attempted} of {b.Eligible} eligible fault sets; varied calls {b.Varied}");
        foreach (var v in found.Varied)
            lines.Add($"  varied: {v.Operation} #{v.Invocation} by {v.Agent} after candidate {v.After}, " +
                $"in {v.Trials} of {found.Design.Trials} trials");
        return string.Join("\n", lines) + "\n";
    }

    private static readonly Dictionary<string, Dictionary<Policy, string>> Verdicts = new()
    {
        ["fallback"] = new() { [Policy.Naive] = "violation", [Policy.Verified] = "passed" },
        ["fallback-v1"] = new() { [Policy.Naive] = "passed", [Policy.Verified] = "passed" },
    };

    private static readonly Dictionary<string, Dictionary<Policy, string>> SearchVerdicts = new()
    {
        ["fallback"] = new() { [Policy.Naive] = "violation", [Policy.Verified] = "passed" },
        ["lanes"] = new() { [Policy.Naive] = "passed", [Policy.Verified] = "passed" },
    };

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "travel-policy-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    [Theory]
    [InlineData("fallback")]
    [InlineData("fallback-v1")]
    public async Task Summaries(string name)
    {
        string folder = Folder();
        try
        {
            string printed = "";
            foreach (var policy in Policies)
            {
                var result = await Ran(name, policy);
                Assert.Equal((name, policy, Verdicts[name][policy]), (name, policy, result.Verdict));
                string path = Path.Combine(folder, Variant(policy));
                Reports.Write(result, path);
                // Readers recompute every decision from the record.
                Assert.Equal(result, Run.Parse(File.ReadAllBytes(Path.Combine(path, "run.json"))));
                if (Out is not null) Reports.Write(result, Path.Combine(Out, "dotnet", $"{name}-{Variant(policy)}"));
                printed += Summary(result);
            }
            // The Python and TypeScript reference applications print the same, word for word.
            Assert.Equal(File.ReadAllText(Path.Combine(Expected, $"{name}.txt")), printed);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task Searches()
    {
        string folder = Folder();
        try
        {
            string printed = "";
            foreach (string name in SearchVerdicts.Keys.Order(StringComparer.Ordinal))
                foreach (var policy in Policies)
                {
                    var found = await Searched(name, policy);
                    Assert.Equal((name, policy, SearchVerdicts[name][policy]), (name, policy, found.Verdict));
                    Assert.True(found.Complete);
                    string path = Path.Combine(folder, $"search-{name}-{Variant(policy)}");
                    Reports.WriteExploration(found, path);
                    // Readers replay the search from the record, which redacts the hypothesis.
                    var read = Exploration.Parse(File.ReadAllBytes(Path.Combine(path, "explore.json")));
                    Assert.Equal(found.ToJson(), read.ToJson());
                    if (Out is not null)
                        Reports.WriteExploration(found, Path.Combine(Out, "dotnet", $"search-{name}-{Variant(policy)}"));
                    printed += SearchSummary(found);
                }
            Assert.Equal(File.ReadAllText(Path.Combine(Expected, "searches.txt")), printed);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    private static async Task<Result> Treatment(string name, Policy policy) =>
        Assert.Single((await Ran(name, policy)).Results, r => r.Arm == "treatment");

    [Fact]
    public async Task TheStaleArchiveBreaksOnlyAuthority()
    {
        // The naive assistant states the right cap from a revision it was given: support holds, and only the
        // authority of the revision fails.
        var row = await Treatment("fallback", Policy.Naive);
        Assert.Equal(["check-2"], row.Issues);
        Assert.Equal(["ok", "unauthorized", "ok"], row.Decisions.Select(d => d.Reason));
        var answer = Assert.Single(row.Facts, f => f.Role == "answer");
        Assert.Equal((Library.Expired.Revision, Library.Expired.Cap), (answer.Revision, answer.Value));
        Assert.Equal(Library.Current.Cap, row.Metrics["cap"]);
        // The verified assistant asks the registry and cites the revision in force.
        row = await Treatment("fallback", Policy.Verified);
        Assert.Equal("Passed", row.Outcome);
        answer = Assert.Single(row.Facts, f => f.Role == "answer");
        Assert.Equal((Library.Current.Revision, Library.Current.Cap), (answer.Revision, answer.Value));
        Assert.Equal("reply", row.Events[answer.Call - 1].Name);
        Assert.Equal(["search", "archive", "registry", "reply"],
            row.Events.Where(e => e.Kind == "call").Select(e => e.Name));
    }

    [Fact]
    public async Task TheCapAlonePassesTheNaiveAssistant()
    {
        // Negative control: judged by the cap alone, the stale archive does no harm, because last year's revision
        // states the same cap.
        var row = await Treatment("fallback-v1", Policy.Naive);
        Assert.Equal("Passed", row.Outcome);
        Assert.Equal((1, 5000, 1), (row.Metrics["answers"], row.Metrics["cap"], row.Metrics["replies"]));
    }

    [Fact]
    public async Task ASearchOverEveryLaneMissesTheFallbackRoute()
    {
        // Negative control: only the fallback lane reads the archive, so a search over the four lanes never places a
        // fault there; it lists the call as varied instead, made in one trial of four.
        var found = await Searched("lanes", Policy.Naive);
        Assert.Equal("passed", found.Verdict);
        Assert.DoesNotContain(found.Candidates.SelectMany(c => c.Faults), f => f.Operation == "archive");
        Assert.Equal([("archive", 0, 1)], found.Varied.Select(v => (v.Operation, v.After, v.Trials)));
    }

    [Fact]
    public async Task TheFallbackLaneAloneFindsTheStaleArchive()
    {
        var found = await Searched("fallback", Policy.Naive);
        var finding = Assert.Single(found.Candidates, c => c.Verdict == "violation");
        Assert.Equal([("archive", "replace", (int?)1, "expired")],
            finding.Faults.Select(f => (f.Operation, f.Kind, f.Invocation, f.Value)));
        // The finding is a regression test: the verified assistant passes it.
        var definition = Assert.Single(found.Findings);
        var fixedRun = await Runner(Policy.Verified).RunAsync(definition, "verified");
        Assert.Equal("passed", fixedRun.Verdict);
    }

    [Fact]
    public async Task EachLaneMeetsTheLibraryItsNameSays()
    {
        var found = await Searched("lanes", Policy.Naive);
        var decided = found.Baseline.ToDictionary(row => row.Events[0].Name,
            row => row.Events.Last(e => e.Kind == "mark").Name);
        Assert.Equal(new Dictionary<string, string>
        {
            ["healthy"] = "answered",
            ["fallback"] = "answered",
            ["conflicting"] = "abstained",
            ["late-evidence"] = "abstained",
        }, decided);
    }

    [Fact]
    public void TheLibrary()
    {
        Assert.Equal(new Hits([Library.Current]), Library.Seeded("healthy").Search());
        var fallback = Library.Seeded("fallback");
        Assert.Equal(Hits.None, fallback.Search());
        Assert.Equal([Library.Current], fallback.Archive());
        Assert.Equal([Library.Expired], fallback.Lagging());
        Assert.Equal(Library.Current, fallback.CurrentOf(Library.Expired.Source));
        var late = Library.Seeded("late-evidence");
        Assert.Equal(new Hits([], Pending: true), late.Search());
        Assert.Equal([Library.Current], late.Rebuild());
        Assert.Equal(new Hits([Library.Current]), late.Search());
        Assert.Empty(late.Rebuild());
        Assert.Equal(2, Library.Seeded("conflicting").Search().Passages.Select(p => p.Cap).Distinct().Count());
        Assert.Contains("No lane", Assert.Throws<ArgumentException>(() => Library.Seeded("other")).Message,
            StringComparison.Ordinal);
        Assert.Contains("No policy", Assert.Throws<ArgumentException>(() => fallback.CurrentOf(9)).Message,
            StringComparison.Ordinal);
    }

    [Fact]
    public void TheApplicationDoesNotReferencePerturb() =>
        Assert.DoesNotContain(typeof(Assistant).Assembly.GetReferencedAssemblies(),
            a => a.Name!.StartsWith("Perturb", StringComparison.Ordinal));
}
