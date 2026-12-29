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

    private static Task<Exploration> Search(string variant, int budget = 256, string? definition = null) =>
        Runner.ExploreAsync(Runner.Parse(definition ?? Definition()), variant, budget: budget);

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
    public async Task AFindingTheEarlierSearchNeverRanIsNew()
    {
        // A budget of 2 stops the earlier search before the lost reply.
        var early = await Search("fixed", budget: 2);
        Assert.False(early.Complete);
        var change = SearchComparison.Compute(early, await Search("broken"));
        Assert.Equal("violation", change.Verdict);
        Assert.Equal("not run", Assert.Single(change.New).Before);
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
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }
}
