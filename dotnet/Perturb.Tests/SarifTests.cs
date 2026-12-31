using System.Text.Json;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// SARIF 2.1.0 beside junit.xml and changes.xml (ADR 0082), through the command line. The commands print to the
/// process's streams, which CliTests captures, so these tests run alone.
/// </summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class SarifTests : IDisposable
{
    private static readonly string[] Rules =
        ["violation", "finding", "new", "incomplete", "unsearched", "lost", "unresolved", "persisting", "masked", "assurance", "moved"];

    private readonly string root = Directory.CreateTempSubdirectory("perturb-sarif-").FullName;

    public void Dispose() => Directory.Delete(root, recursive: true);

    private static string Repository(params string[] parts)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine([directory.FullName, .. parts]);
            if (Path.Exists(path)) return path;
        }
        throw new FileNotFoundException(Path.Combine(parts));
    }

    // A copy of experiments/refund.json at a path that needs percent-encoding.
    private string Input()
    {
        string folder = Path.Combine(root, "a b");
        Directory.CreateDirectory(folder);
        string file = Path.Combine(folder, "ü+.json");
        File.Copy(Repository("experiments", "refund.json"), file);
        return file;
    }

    // Each result as rule, level and message, after checking the log's frame, its rules and that every result is
    // located at the first line of a URI that ends with the given text.
    private static List<(string Rule, string Level, string Text)> Results(string file, string uriEnd)
    {
        using var log = JsonDocument.Parse(File.ReadAllBytes(file));
        var document = log.RootElement;
        Assert.Equal("https://json.schemastore.org/sarif-2.1.0.json", document.GetProperty("$schema").GetString());
        Assert.Equal("2.1.0", document.GetProperty("version").GetString());
        var run = Assert.Single(document.GetProperty("runs").EnumerateArray());
        var driver = run.GetProperty("tool").GetProperty("driver");
        Assert.Equal("Perturb", driver.GetProperty("name").GetString());
        Assert.Equal(Rules, driver.GetProperty("rules").EnumerateArray().Select(r => r.GetProperty("id").GetString()));
        var results = new List<(string Rule, string Level, string Text)>();
        foreach (var result in run.GetProperty("results").EnumerateArray())
        {
            string rule = result.GetProperty("ruleId").GetString()!;
            Assert.Equal(Array.IndexOf(Rules, rule), result.GetProperty("ruleIndex").GetInt32());
            var at = Assert.Single(result.GetProperty("locations").EnumerateArray()).GetProperty("physicalLocation");
            string uri = at.GetProperty("artifactLocation").GetProperty("uri").GetString()!;
            Assert.EndsWith(uriEnd, uri, StringComparison.Ordinal);
            Assert.DoesNotContain('\\', uri);
            Assert.Equal(1, at.GetProperty("region").GetProperty("startLine").GetInt32());
            results.Add((rule, result.GetProperty("level").GetString()!,
                result.GetProperty("message").GetProperty("text").GetString()!));
        }
        return results;
    }

    [Fact]
    public async Task AFailedArmIsAnErrorAndAPassingRunHasNoResult()
    {
        string input = Input(), broken = Path.Combine(root, "broken"), fixedRun = Path.Combine(root, "fixed");
        Assert.Equal(1, await Commands.ExecuteAsync(["run", input, "--variant", "broken", "--out", broken, "--sarif"]));
        Assert.Equal(
            [.. Enumerable.Range(1, 3).Select(n => ("violation", "error",
                $"refund-acknowledgement-loss: trial {n} treatment: Failed check-1 (max refunds 1, observed 2)"))],
            Results(Path.Combine(broken, "report.sarif"), "/a%20b/%C3%BC%2B.json"));
        Assert.Equal(0, await Commands.ExecuteAsync(["run", input, "--out", fixedRun, "--sarif"]));
        Assert.Empty(Results(Path.Combine(fixedRun, "report.sarif"), "/a%20b/%C3%BC%2B.json"));
        // A record read back points at the record.
        Assert.Equal(1, await Commands.ExecuteAsync(
            ["report", Path.Combine(broken, "run.json"), "--out", Path.Combine(root, "read"), "--sarif"]));
        Assert.Equal(3, Results(Path.Combine(root, "read", "report.sarif"), "/broken/run.json").Count);
        // Without --sarif nothing is written, and a reused folder loses its old log.
        Assert.Equal(1, await Commands.ExecuteAsync(["run", input, "--variant", "broken", "--out", fixedRun]));
        Assert.False(File.Exists(Path.Combine(fixedRun, "report.sarif")));
        Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--out", fixedRun, "--sarif", "--sarif"]));
        Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--out", fixedRun, "--sarif=yes"]));
        Assert.Equal(2, await Commands.ExecuteAsync(["validate", input, "--sarif"]));
    }

    [Fact]
    public async Task AnExplorationAndAComparisonStateFindingsAndWhatTheyCannotVouchFor()
    {
        string gate = Repository("experiments", "explore", "refund-gate.json");
        string broken = Path.Combine(root, "broken"), fixedSearch = Path.Combine(root, "fixed"), cut = Path.Combine(root, "cut");
        Assert.Equal(1, await Commands.ExecuteAsync(["explore", gate, "--variant", "broken", "--out", broken, "--sarif"]));
        Assert.Equal(
            [("finding", "error", "refund-gate: finding-1.json: response_loss on issue_refund #1 by agent: check-1")],
            Results(Path.Combine(broken, "explore.sarif"), "/explore/refund-gate.json"));
        Assert.Equal(0, await Commands.ExecuteAsync(["explore", gate, "--out", fixedSearch, "--sarif"]));
        Assert.Empty(Results(Path.Combine(fixedSearch, "explore.sarif"), "/explore/refund-gate.json"));
        Assert.Equal(3, await Commands.ExecuteAsync(
            ["explore", gate, "--variant", "broken", "--budget", "2", "--out", cut, "--sarif"]));
        Assert.Equal([("incomplete", "warning", "refund-gate: the budget or a stop ended the search")],
            Results(Path.Combine(cut, "explore.sarif"), "/explore/refund-gate.json"));
        string later = Path.Combine(broken, "explore.json"), changes = Path.Combine(root, "changes");
        Assert.Equal(1, await Commands.ExecuteAsync(
            ["compare-search", Path.Combine(fixedSearch, "explore.json"), later, "--out", changes, "--sarif"]));
        Assert.Equal(
            [("new", "error",
                "refund-gate: new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1")],
            Results(Path.Combine(changes, "changes.sarif"), "/broken/explore.json"));
        // A fixed finding is no result.
        Assert.Equal(0, await Commands.ExecuteAsync(
            ["compare-search", later, Path.Combine(fixedSearch, "explore.json"), "--out", changes, "--sarif"]));
        Assert.Empty(Results(Path.Combine(changes, "changes.sarif"), "/fixed/explore.json"));
    }
}
