using System.Text.Json;
using System.Xml.Linq;
using Xunit;

namespace Perturb.Tests;

/// <summary>Comparing the findings of two explorations of one definition (ADR 0039).</summary>
public sealed class SearchComparisonTests
{
    private static readonly Runner Runner = new(ScenarioRegistry.BuiltIns());

    private static readonly Fault Lost = new("issue_refund", "response_loss", "agent", Invocation: 1);

    private static string Repository(params string[] parts)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine([directory.FullName, .. parts]);
            if (File.Exists(path)) return path;
        }
        throw new FileNotFoundException(string.Join('/', parts));
    }

    private static string Definition() => File.ReadAllText(Repository("experiments", "explore", "refund-gate.json"));

    private static Task<Exploration> Search(string variant, int budget = 256, string? definition = null,
        int depth = 2) =>
        Runner.ExploreAsync(Runner.Parse(definition ?? Definition()), variant, depth: depth, budget: budget);

    private static string Read(params string[] parts) => File.ReadAllText(Repository(parts));

    private static string Named(IEnumerable<Fault> faults) =>
        string.Join(" + ", faults.Select(f => $"{f.Kind} {f.Operation} {f.Invocation}"));

    // The search with edit applied to each candidate, in memory.
    private static Exploration Edited(Exploration search, Func<Candidate, Candidate> edit) =>
        search with { Candidates = [.. search.Candidates.Select(edit)] };

    private static Exploration Verified(Exploration exploration, string directory)
    {
        Reports.WriteExploration(exploration, directory);
        return Exploration.Parse(File.ReadAllBytes(Path.Combine(directory, "explore.json")));
    }

    private static string Temporary() => Path.Combine(Path.GetTempPath(), $"perturb-changes-{Guid.NewGuid():N}");

    [Fact]
    public async Task ANewFindingFailsAndAFixedOnePasses()
    {
        var fixedSearch = await Search("fixed");
        var broken = await Search("broken");
        Assert.Equal(("passed", "violation"), (fixedSearch.Verdict, broken.Verdict));
        string directory = Temporary();
        try
        {
            // One side as written and verified, the other in memory: the redacted hypothesis still matches.
            var regressed = SearchComparison.Compute(fixedSearch, Verified(broken, Path.Combine(directory, "broken")));
            Assert.Equal("violation", regressed.Verdict);
            var change = Assert.Single(regressed.New);
            Assert.Equal((1, "passed", "violation"), (change.Finding, change.Before, change.After));
            Assert.Equal([Lost], change.Faults);
            Assert.Equal(["check-1"], change.Issues);
            Assert.Empty(regressed.Persisting);
            Assert.Empty(regressed.Fixed);
            var improved = SearchComparison.Compute(broken, Verified(fixedSearch, Path.Combine(directory, "fixed")));
            Assert.Equal(("passed", 0), (improved.Verdict, improved.New.Count));
            var repaired = Assert.Single(improved.Fixed);
            Assert.Equal(("violation", "passed"), (repaired.Before, repaired.After));
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public async Task AKnownFindingDoesNotFailTheComparison()
    {
        var broken = await Search("broken");
        var known = SearchComparison.Compute(broken, broken);
        Assert.Equal(("passed", 0, 0), (known.Verdict, known.New.Count, known.Fixed.Count));
        Assert.Equal([Lost], Assert.Single(known.Persisting).Faults);
        // The later search still fails on its own.
        Assert.Equal("violation", known.After.Verdict);
    }

    [Fact]
    public async Task AFindingACutEarlierSearchNeverRanIsUnsearched()
    {
        // A budget of 2 stops the earlier search before the lost reply, so it cannot say whether the later finding is
        // new.
        var early = await Search("fixed", budget: 2);
        Assert.False(early.Complete);
        var change = SearchComparison.Compute(early, await Search("broken"));
        Assert.Equal("incomplete", change.Verdict);
        Assert.Empty(change.New);
        Assert.Equal("not run", Assert.Single(change.Unsearched).Before);
        Assert.Equal(["the earlier search could not cover 1 later finding: explore the baseline again with the same " +
            "depth, budget and kinds"], change.Reasons);
        // Negative control: the complete earlier search calls it new.
        Assert.Equal("violation", SearchComparison.Compute(await Search("fixed"), await Search("broken")).Verdict);
    }

    [Fact]
    public async Task ASupersetOfAnEarlierFindingIsMaskedNotNew()
    {
        // The fixed agent retries a failed notification once. Two failures in a row still break check-1, which the
        // broken agent's search never ran: each pair contains one of its findings.
        string canary = Read("experiments", "compare", "canary.json");
        var broken = await Search("broken", definition: canary);
        var fixedSearch = await Search("fixed", definition: canary);
        var change = SearchComparison.Compute(broken, fixedSearch);
        Assert.Equal("passed", change.Verdict);
        Assert.Empty(change.New);
        Assert.Empty(change.Unsearched);
        Assert.Empty(change.Lost);
        Assert.Equal(["1 not run check-1", "1 not run check-1", "2 not run check-1", "2 not run check-1"],
            change.Masked.Select(m => $"{string.Join(",", m.By!)} {m.Before} {string.Join(' ', m.Issues)}"));
        Assert.Equal(["fail notify 1", "timeout notify 1"], change.Fixed.Select(c => Named(c.Faults)));
        Assert.Equal("  masked finding-1: fail on notify #1 by agent then fail on notify #2 by agent (by finding-1 " +
            "before): check-1", change.Lines()[1]);
        // A masked finding that breaks a check none of its earlier findings broke leaves the comparison incomplete.
        var first = fixedSearch.Candidates.First(c => c.Verdict == "violation");
        var other = Edited(fixedSearch, c => ReferenceEquals(c, first) ? c with { Issues = ["check-2"] } : c);
        var hidden = SearchComparison.Compute(broken, other);
        Assert.Equal("incomplete", hidden.Verdict);
        Assert.Equal(["1 later finding breaks another check than the findings that hid it"], hidden.Reasons);
        // Every earlier finding inside the set counts: one on the second call that broke check-2 explains it.
        var second = new Candidate([new Fault("notify", "fail", "agent", Invocation: 2)], "violation", ["check-2"], [],
            new Treatments(0, 1, 0));
        var both = broken with { Candidates = [.. broken.Candidates, second] };
        var explained = SearchComparison.Compute(both, other);
        Assert.Equal("1,3", string.Join(",", explained.Masked[0].By!));
        Assert.Equal(("passed", 0), (explained.Verdict, explained.Reasons.Count));
    }

    [Fact]
    public async Task AMaskedFindingOfAnotherCheckIsAReasonButANewOneFails()
    {
        // Fixing the in-flight agent exposes four pairs the broken agent's search skipped, which break check-1 where
        // its findings broke check-4, and two findings on a call it never made.
        string inflight = Read("experiments", "attempts", "inflight.json");
        var change = SearchComparison.Compute(await Search("broken", definition: inflight),
            await Search("fixed", definition: inflight));
        Assert.Equal("violation", change.Verdict);
        Assert.Equal(["fail refund_status 1", "timeout refund_status 1"], change.New.Select(c => Named(c.Faults)));
        Assert.Equal(["1", "1", "2", "2"], change.Masked.Select(m => string.Join(",", m.By!)));
        Assert.Equal(["4 later findings break another check than the findings that hid them"], change.Reasons);
    }

    [Fact]
    public async Task AKnownFaultSetThatBreaksAnotherCheckIsNew()
    {
        var broken = await Search("broken", definition: Read("experiments", "compare", "canary.json"));
        var first = broken.Candidates.First(c => c.Verdict == "violation");
        var more = Edited(broken, c => ReferenceEquals(c, first) ? c with { Issues = ["check-1", "check-2"] } : c);
        var change = SearchComparison.Compute(broken, more);
        Assert.Equal("violation", change.Verdict);
        var fresh = Assert.Single(change.New);
        Assert.Equal(("violation", "check-1 check-2"), (fresh.Before, string.Join(' ', fresh.Issues)));
        Assert.Single(change.Persisting);
        // Negative control: breaking fewer checks is still the known finding.
        var fewer = SearchComparison.Compute(more, broken);
        Assert.Equal(("passed", 2, 0), (fewer.Verdict, fewer.Persisting.Count, fewer.New.Count));
    }

    [Fact]
    public async Task AFindingTheEarlierSearchCouldNotReachIsUnsearched()
    {
        string inflight = Read("experiments", "attempts", "inflight.json");
        var shallow = await Search("fixed", definition: inflight, depth: 1);
        var deep = await Search("fixed", definition: inflight);
        var change = SearchComparison.Compute(shallow, deep);
        Assert.Equal("incomplete", change.Verdict);
        string[] pairs = ["fail refund 1 + fail refund 2", "fail refund 1 + timeout refund 2",
            "timeout refund 1 + fail refund 2", "timeout refund 1 + timeout refund 2"];
        Assert.Equal(pairs, change.Unsearched.Select(c => Named(c.Faults)));
        Assert.Equal((0, 2), (change.New.Count, change.Persisting.Count));
        Assert.Equal(["the earlier search could not cover 4 later findings: explore the baseline again with the same " +
            "depth, budget and kinds"], change.Reasons);
        // Negative control: had the earlier search gone as deep, they are new.
        var deeper = shallow with { Depth = 2 };
        Assert.Equal(4, SearchComparison.Compute(deeper, deep).New.Count);
        // An earlier candidate that did not finish could not be extended: the findings that contain it are
        // unsearched, the others stay new.
        var stalled = Edited(deeper, c => Named(c.Faults) == "fail refund 1" ? c with { Verdict = "incomplete" } : c);
        var split = SearchComparison.Compute(stalled, deep);
        Assert.Equal(pairs[..2], split.Unsearched.Select(c => Named(c.Faults)));
        Assert.Equal(2, split.New.Count);
        // So is a finding whose own set the earlier search left incomplete.
        var pair = deep.Candidates.First(c => c.Faults.Count == 2);
        var ran = deeper with
        {
            Candidates = [.. deeper.Candidates, new Candidate(pair.Faults, "incomplete", [], [], new Treatments(0, 0, 0))]
        };
        Assert.Equal(["incomplete"], SearchComparison.Compute(ran, deep).Unsearched.Select(c => c.Before));
        // And one with a kind the earlier search had not registered.
        var cut = Edited(deep, c => ReferenceEquals(c, pair)
            ? c with { Faults = [c.Faults[0], c.Faults[1] with { Kind = "cut" }] }
            : c);
        var registered = new Registered(deep.Registered!.Operations,
            new Dictionary<string, FaultPhase> { ["cut"] = FaultPhase.Response });
        cut = cut with { Registered = registered };
        Assert.Equal(["fail refund 1 + cut refund 2"],
            SearchComparison.Compute(deeper, cut).Unsearched.Select(c => Named(c.Faults)));
        var known = deeper with { Registered = registered };
        Assert.Empty(SearchComparison.Compute(known, cut).Unsearched);
    }

    [Fact]
    public async Task ACallTheLaterSearchMakesOnlySometimesIsLost()
    {
        // Every second request of the fixed agent goes to the new payments API, so the refund the broken agent's search
        // placed faults on varies.
        string rollout = Read("experiments", "compare", "canary-rollout.json");
        var broken = await Search("broken", definition: rollout);
        var fixedSearch = await Search("fixed", definition: rollout);
        string directory = Temporary();
        try
        {
            var change = Reports.WriteSearchComparison(broken, fixedSearch, directory);
            Assert.Equal("incomplete", change.Verdict);
            var lost = Assert.Single(change.Lost);
            Assert.Equal((0, "issue_refund", "agent", 1, 1),
                (lost.Faults.Count, lost.Operation, lost.Agent, lost.Invocation, lost.Trials));
            Assert.Equal(["1 call that the earlier search covered now varies"], change.Reasons);
            Assert.Equal(["  lost: issue_refund #1 by agent (made in only 1 later trial)",
                "  1 call that the earlier search covered now varies"], change.Lines().TakeLast(2));
            var suite = XDocument.Load(Path.Combine(directory, "changes.xml")).Root!;
            Assert.Equal("8 0 2 4", string.Join(' ', new[] { "tests", "failures", "errors", "skipped" }
                .Select(k => (string?)suite.Attribute(k))));
            Assert.Equal("incomplete masked masked masked masked lost", string.Join(' ', suite.Descendants()
                .Where(e => e.Name != "testcase").Select(e => (string?)e.Attribute("message"))));
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
        // A call counts after the same fault set: one the earlier search extended, not one it found.
        int After(string name) => broken.Candidates.Select((c, i) => (c, i)).First(p => Named(p.c.Faults) == name).i + 1;
        var extended = broken with { Varied = [new VariedCall(After("fail issue_refund 1"), "notify", "agent", 1, 1)] };
        var call = Assert.Single(SearchComparison.Compute(broken, extended).Lost);
        Assert.Equal(("fail issue_refund 1", "notify", 1), (Named(call.Faults), call.Operation, call.Invocation));
        var found = broken with { Varied = [new VariedCall(After("fail notify 1"), "notify", "agent", 2, 1)] };
        Assert.Empty(SearchComparison.Compute(broken, found).Lost);
    }

    [Fact]
    public async Task ACallTheLaterAgentNoLongerMakesIsNotLost()
    {
        // The v1 checks judge the end state, which the broken in-flight agent keeps without its status read; its
        // findings on that read are unresolved.
        string definition = Read("experiments", "attempts", "inflight-v1.json")
            .Replace("perturb.dev/v1", "perturb.dev/v3alpha1", StringComparison.Ordinal);
        var change = SearchComparison.Compute(await Search("fixed", definition: definition, depth: 1),
            await Search("broken", definition: definition, depth: 1));
        Assert.Equal(("passed", 0, 0), (change.Verdict, change.Lost.Count, change.New.Count));
        Assert.Equal(["refund_status not run", "refund_status not run"],
            change.Unresolved.Select(c => $"{c.Faults[0].Operation} {c.After}"));
    }

    [Fact]
    public async Task ACutLaterSearchCannotVouchForWhatItDidNotRun()
    {
        var change = SearchComparison.Compute(await Search("broken"), await Search("broken", budget: 2));
        Assert.Equal("incomplete", change.Verdict);
        Assert.Empty(change.New);
        Assert.Empty(change.Persisting);
        var unresolved = Assert.Single(change.Unresolved);
        Assert.Equal([Lost], unresolved.Faults);
        Assert.Equal("not run", unresolved.After);
        Assert.Equal(["the budget or a stop ended the later search"], change.Reasons);
        // Negative control: the same search with the budget it needs is complete.
        Assert.Empty(SearchComparison.Compute(await Search("broken"), await Search("fixed")).Reasons);
    }

    [Fact]
    public async Task ALaterControlThatFailsFailsTheComparison()
    {
        string strict = Definition().Replace("\"limit\":1", "\"limit\":0", StringComparison.Ordinal);
        var failing = await Search("fixed", definition: strict);
        Assert.Equal(("violation", 0), (failing.Control, failing.Candidates.Count));
        var change = SearchComparison.Compute(failing, failing);
        Assert.Equal("violation", change.Verdict);
        Assert.Equal(["the later control is violation: the control must pass to explore"], change.Reasons);
    }

    [Fact]
    public async Task SearchesOfDifferentDefinitionsAreRefused()
    {
        string other = Definition().Replace("\"seed\": 42", "\"seed\": 43", StringComparison.Ordinal);
        var seeded = await Search("fixed", definition: other);
        var plain = await Search("fixed");
        var error = Assert.Throws<ArgumentException>(() => SearchComparison.Compute(plain, seeded));
        Assert.Contains("same executable experiment definition", error.Message);
    }

    [Fact]
    public async Task TheReportFailsANewFindingInJUnitAndNeverMixesFolders()
    {
        var fixedSearch = await Search("fixed");
        var broken = await Search("broken");
        string directory = Temporary();
        try
        {
            string changes = Path.Combine(directory, "changes");
            var change = Reports.WriteSearchComparison(fixedSearch, broken, changes);
            using var written = JsonDocument.Parse(File.ReadAllText(Path.Combine(changes, "changes.json")));
            Assert.Equal("violation", written.RootElement.GetProperty("verdict").GetString());
            var suite = XDocument.Load(Path.Combine(changes, "changes.xml")).Root!;
            Assert.Equal(("2", "1", "0"), ((string?)suite.Attribute("tests"), (string?)suite.Attribute("failures"),
                (string?)suite.Attribute("errors")));
            var failed = Assert.Single(suite.Elements("testcase"), c => c.Element("failure") is not null);
            Assert.Equal("response_loss on issue_refund #1 by agent", (string?)failed.Attribute("name"));
            Assert.Equal(["  new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1"],
                change.Lines().Skip(1));
            string search = Path.Combine(directory, "search");
            Reports.WriteExploration(broken, search);
            Assert.Throws<ArgumentException>(() => Reports.WriteSearchComparison(fixedSearch, broken, search));
            // Another kind of output in a reused folder removes the stale comparison.
            Reports.WriteExploration(broken, changes);
            Assert.False(File.Exists(Path.Combine(changes, "changes.json")));
            Assert.False(File.Exists(Path.Combine(changes, "changes.xml")));
            Assert.False(File.Exists(Path.Combine(changes, "changes.html")));
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    // The junit.xml WriteExploration writes: its tests, failures and errors, then each testcase's name and outcome.
    private static (string Counts, string[] Cases) JUnit(Exploration exploration)
    {
        string directory = Temporary();
        try
        {
            Reports.WriteExploration(exploration, directory);
            string path = Path.Combine(directory, "junit.xml");
            Assert.True(File.Exists(path));
            var suite = XDocument.Load(path).Root!;
            string counts = string.Join(' ', new[] { "tests", "failures", "errors", "skipped" }
                .Select(a => (string?)suite.Attribute(a)));
            return (counts, [.. suite.Elements("testcase").Select(c => (string?)c.Attribute("name") + string.Concat(
                c.Elements().Select(o => $" {o.Name.LocalName} {(string?)o.Attribute("message")}: {o.Value}")))]);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public async Task AnExplorationReportFailsEachFindingInJUnit()
    {
        var (counts, cases) = JUnit(await Search("broken"));
        Assert.Equal("2 1 0 0", counts);
        Assert.Equal(["search", "response_loss on issue_refund #1 by agent failure finding-1.json: check-1"], cases);
        // Negative control: the fixed agent passes every candidate, and nothing fails.
        (counts, cases) = JUnit(await Search("fixed"));
        Assert.Equal(("1 0 0 0", "search"), (counts, Assert.Single(cases)));
    }

    [Fact]
    public async Task AnExplorationJUnitErrsWhenTheSearchCannotVouch()
    {
        var fixedSearch = await Search("fixed");
        var cut = await Search("broken", budget: 2);
        var sized = fixedSearch with { Complete = false, Boundary = fixedSearch.Boundary! with { Size = 1 } };
        var still = Edited(fixedSearch, c => c with { Verdict = "ineffective" });
        var stalled = Edited(fixedSearch, c => c with { Verdict = "incomplete" });
        var empty = fixedSearch with { Candidates = [] };
        string strict = Definition().Replace("\"limit\":1", "\"limit\":0", StringComparison.Ordinal);
        var failing = await Search("fixed", definition: strict);
        foreach (var (search, reason) in new[]
        {
            (cut, "the budget or a stop ended the search"),
            (sized, "the size of explore.json ended the search"),
            (still, "every candidate changed nothing"),
            (stalled, $"{fixedSearch.Candidates.Count} candidates did not finish with evidence"),
            (empty, "the search ran no candidate")
        })
        {
            var (counts, cases) = JUnit(search);
            Assert.Equal(("1 0 1 0", $"search error incomplete: {reason}"), (counts, cases[0]));
        }
        var (failed, failures) = JUnit(failing);
        Assert.Equal(("1 1 0 0", "search failure violation: the control is violation: the control must pass to explore"),
            (failed, Assert.Single(failures)));
        // Negative control: a complete search vouches, and the report fails exactly when the command lines exit 1 and
        // errs whenever they exit 3.
        var (vouched, passed) = JUnit(fixedSearch);
        Assert.Equal(("1 0 0 0", "search"), (vouched, Assert.Single(passed)));
        foreach (var search in new[] { await Search("broken"), fixedSearch, cut, sized, still, stalled, empty, failing })
        {
            string[] counts = JUnit(search).Counts.Split(' ');
            Assert.Equal(search.Verdict == "violation", counts[1] != "0");
            Assert.Equal(search.Verdict == "incomplete", counts[2] != "0");
        }
    }

    [Fact]
    public async Task TheComparisonPageEmbedsTheDocumentItStates()
    {
        var fixedSearch = await Search("fixed");
        var broken = await Search("broken");
        string directory = Temporary();
        try
        {
            foreach (var (before, after, name) in new[] { (fixedSearch, broken, "regressed"), (broken, fixedSearch, "repaired") })
            {
                string changes = Path.Combine(directory, name);
                Reports.WriteSearchComparison(before, after, changes);
                string page = File.ReadAllText(Path.Combine(changes, "changes.html"));
                const string Marker = "<script type=\"application/json\" id=\"perturb-data\">";
                Assert.DoesNotContain("__PERTURB_DATA__", page, StringComparison.Ordinal);
                int start = page.IndexOf(Marker, StringComparison.Ordinal) + Marker.Length;
                Assert.True(start >= Marker.Length);
                using var embedded = JsonDocument.Parse(page[start..page.IndexOf("</script>", start, StringComparison.Ordinal)]);
                using var written = JsonDocument.Parse(File.ReadAllText(Path.Combine(changes, "changes.json")));
                Assert.True(JsonElement.DeepEquals(embedded.RootElement, written.RootElement), name);
            }
            // Negative control: the two comparisons embed different documents.
            Assert.NotEqual(File.ReadAllText(Path.Combine(directory, "regressed", "changes.json")),
                File.ReadAllText(Path.Combine(directory, "repaired", "changes.json")));
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    private sealed class Body(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial);
    }

    // A search of an agent that looks the given number of times, then tells, and tells again up to retries times while
    // telling fails, or shaken times once a look failed, for a definition whose fail on tell lasts two calls.
    private static Task<Exploration> Told(int looks, int retries, int? shaken = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe",
            new Dictionary<string, OperationKind> { ["look"] = OperationKind.Call, ["tell"] = OperationKind.Call },
            _ => new Body(async trial =>
            {
                int tries = retries;
                for (int i = 0; i < looks; i++)
                {
                    try
                    {
                        await trial.CallAsync("look", _ => Task.FromResult(0));
                    }
                    catch (InjectedFault)
                    {
                        tries = shaken ?? retries;
                    }
                }
                for (int i = 0; i <= tries; i++)
                {
                    try
                    {
                        await trial.CallAsync("tell", _ => Task.FromResult(0));
                        return new Dictionary<string, int> { ["told"] = 1 };
                    }
                    catch (InjectedFault)
                    {
                    }
                }
                return new Dictionary<string, int> { ["told"] = 0 };
            }));
        var runner = new Runner(registry);
        return runner.ExploreAsync(runner.Parse("""
            {"apiVersion":"perturb.dev/v3alpha1","name":"told","target":"probe","trials":1,"seed":0,
             "hypothesis":"A failed tell is told again.",
             "faults":[{"operation":"look","kind":"fail"},{"operation":"tell","kind":"fail","limit":2}],"checks":[{"kind":"min","metric":"told","limit":1}]}
            """));
    }

    [Fact]
    public async Task AFailureThatLastsIsMaskedByTheFailItContains()
    {
        // #76: the agent that never tells again fails the fail at its tell, so its search skips the failure that lasts
        // from that call; the agent that tells again passes that fail and fails the failure that lasts, which the
        // comparison takes as masked, not new.
        Fault[] lasting = [new("tell", "fail", "agent", Start: 1, Limit: 2)];
        var change = SearchComparison.Compute(await Told(0, 0), await Told(0, 1));
        var masked = Assert.Single(change.Masked, m => m.Faults.SequenceEqual(lasting));
        Assert.Equal([1], masked.By!);
        Assert.Empty(change.New);
        Assert.Equal("passed", change.Verdict);
        // Negative control: an earlier agent that looked first listed its tell at call 2, so it never skipped a failure
        // that lasts from call 1.
        var moved = SearchComparison.Compute(await Told(1, 0), await Told(0, 1));
        Assert.Equal(lasting, Assert.Single(moved.New).Faults);
        Assert.Equal("violation", moved.Verdict);
    }

    [Fact]
    public async Task AFailureThatLastsAfterAFaultIsMaskedByTheFailItContains()
    {
        // #76: after a failed look the earlier agent never tells again, so its search finds the fail at its tell there
        // and skips the failure that lasts from that call; the later agent tells once more and fails only the failure
        // that lasts, found after the same look.
        var change = SearchComparison.Compute(await Told(1, 2, 0), await Told(1, 2, 1));
        var lasting = new Fault("tell", "fail", "agent", Start: 2, Limit: 2);
        Fault[][] masked = [[new("look", "fail", "agent", Invocation: 1), lasting],
            [new("look", "timeout", "agent", Invocation: 1), lasting]];
        Assert.Equal(masked, change.Masked.Select(m => m.Faults));
        Assert.Equal([1, 3], change.Masked.Select(m => Assert.Single(m.By!)));
        Assert.Empty(change.New);
        Assert.Equal("passed", change.Verdict);
    }
}
