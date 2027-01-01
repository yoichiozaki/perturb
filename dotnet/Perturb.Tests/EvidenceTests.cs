using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// The evidence of semantic profiles: what the perturb.dev/v2 reader makes of the runs and searches that Perturb 1.20
/// wrote (ADR 0092), and what a host's tape leaves in an arm that ends early.
/// </summary>
public sealed class EvidenceTests
{
    private static JsonNode Vectors(string name) =>
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Profiled.Root, "conformance", name)))!;

    private static JsonNode Search(string name) => JsonNode.Parse(File.ReadAllBytes(Profiled.Corpus($"searches/{name}.json")))!;

    private static SemanticSearch Parse(JsonNode search) => SemanticSearch.Parse(Encoding.UTF8.GetBytes(search.ToJsonString()));

    // A reader refuses with either, and the command line reports both with exit 2; any other exception is a crash.
    private static void Refused(Action read)
    {
        var error = Assert.ThrowsAny<Exception>(read);
        Assert.True(error is FormatException or JsonException, error.ToString());
    }

    public static TheoryData<string, string, string, string, string> Cases()
    {
        var data = new TheoryData<string, string, string, string, string>();
        foreach (var domain in new[] { "refund", "policy", "authority" })
            foreach (var row in Vectors($"semantic-{domain}.json").AsArray())
                data.Add(domain, row![0]!.GetValue<string>(), row[1]!.GetValue<string>(), row[2]!.GetValue<string>(),
                    row[3]!.GetValue<string>());
        return data;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public void AFrozenRunDecidesItsCase(string domain, string which, string variant, string verdict, string reason)
    {
        var run = Profiled.Frozen($"{domain}-{which}-{variant}");
        Assert.Equal(new SemanticPlan($"{domain}.v1", which, Seed: 42), run.Design);
        Assert.Equal((variant, verdict), (run.Variant, run.Verdict));
        Assert.Equal(2, run.Results.Count);
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Contains(run.Results[1].Events, e => e.Rule == 1);
        if (reason != "") Assert.Contains(run.Decisions[1], d => d.Reason == reason);
    }

    [Theory]
    [InlineData("refund-stale-fixed-stopped", "Aborted", "aborted")]
    [InlineData("refund-stale-fixed-deadline", "Aborted", "deadline")]
    [InlineData("refund-stale-fixed-infrastructure", "Infrastructure Error", "infrastructure")]
    [InlineData("proposal-swap-fixed-unhandled", "Failed", "unhandled")]
    public void ARunThatEndedEarlyKeepsNoProjection(string name, string outcome, string issue)
    {
        var run = Profiled.Frozen(name);
        Assert.Equal((outcome, issue), (run.Results[^1].Outcome, Assert.Single(run.Results[^1].Issues)));
        Assert.Empty(run.Facts[^1]);
        Assert.Empty(run.Decisions[^1]);
        var document = JsonNode.Parse(run.ToJson())!;
        document["results"]!.AsArray()[^1]!["facts"] = new JsonArray(new JsonObject
        {
            ["slot"] = run.Results[^1].Arm == "control" ? 1 : 65,
            ["fact"] = new JsonObject
            {
                ["role"] = "request",
                ["subject"] = 1,
                ["value"] = 0,
                ["revision"] = 0,
                ["actor"] = 0,
                ["unit"] = 0,
                ["source"] = 0,
                ["complete"] = true,
                ["anchor"] = 0
            }
        });
        Assert.Contains("Terminal rows must discard", Assert.Throws<FormatException>(
            () => SemanticRun.Parse(Encoding.UTF8.GetBytes(document.ToJsonString()))).Message);
    }

    [Fact]
    public void ATreatmentWithoutItsCallWasNotExposed()
    {
        var run = Profiled.Frozen("refund-stale-fixed-miss");
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Contains("miss-1", run.Results[1].Issues);
        Assert.Equal("incomplete", run.Verdict);
    }

    public static TheoryData<int> Rejections()
    {
        var data = new TheoryData<int>();
        for (int i = 0; i < Vectors("semantic-rejections.json").AsArray().Count; i++) data.Add(i);
        return data;
    }

    [Theory]
    [MemberData(nameof(Rejections))]
    public void AnEditedRunIsRefused(int index)
    {
        var row = Vectors("semantic-rejections.json")[index]!;
        var document = JsonNode.Parse(File.ReadAllBytes(Profiled.Corpus("records/refund-stale-fixed.json")))!;
        var parts = row[0]!.GetValue<string>().Split('.');
        var node = document;
        foreach (var part in parts[..^1])
            node = node is JsonArray array ? array[int.Parse(part, System.Globalization.CultureInfo.InvariantCulture)]! : node[part]!;
        if (node is JsonArray items)
            items[int.Parse(parts[^1], System.Globalization.CultureInfo.InvariantCulture)] = row[1]?.DeepClone();
        else node[parts[^1]] = row[1]?.DeepClone();
        Refused(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    [Fact]
    public async Task LaterPaymentsDoNotRepairEarlierClaims()
    {
        var run = await Profiled.RunAsync("refund.v1", "stale", scenario: async (trial, tape) =>
        {
            tape.Add(new("request", 1));
            await trial.ReadAsync("status", _ => Task.FromResult("current"));
            tape.Add(new("ledger", 1, 0, 1));
            tape.Add(new("available", 1, 1, 1));
            tape.Add(new("reply", 1, 1));
            await trial.WriteAsync("post", _ => Task.FromResult(new Receipt<int>(1, true)));
            tape.Add(new("ledger", 1, 1, 2));
            tape.Add(new("reply", 1, 1));
            tape.Add(new("closed", 1));
        });
        var row = Assert.Single(run.Results);
        Assert.Equal(["check-2"], row.Issues);
        Assert.Equal(new Decision(false, "truth", 4, 2), row.Decisions[1]);
    }

    [Fact]
    public async Task DefectsLatchAndTheTapeCloses()
    {
        Tape? retained = null;
        var result = await Profiled.RunAsync("refund.v1", "stale", scenario: (_, tape) =>
        {
            retained = tape;
            Assert.Throws<FormatException>(() => tape.Add(new("PRIVATE_SENTINEL")));
            return Task.CompletedTask;
        });
        Assert.Equal("Infrastructure Error", Assert.Single(result.Results).Outcome);
        Assert.DoesNotContain("PRIVATE_SENTINEL", result.ToJson());
        Assert.Throws<InvalidOperationException>(() => retained!.Add(new("request", 1)));
        var stopped = await Profiled.RunAsync("refund.v1", "stale", stop: () => true);
        Assert.Equal("Aborted", Assert.Single(stopped.Results).Outcome);
    }

    [Fact]
    public async Task DeadlineAndOverflowDiscardPartialObservations()
    {
        var timeout = await Profiled.RunAsync("refund.v1", "stale", deadlineMs: 100, scenario: async (trial, tape) =>
        {
            tape.Add(new("request", 1));
            await trial.ReadAsync("status", async token =>
            {
                await Task.Delay(1000, token);
                return "current";
            });
        });
        var late = Assert.Single(timeout.Results);
        Assert.Equal(["deadline"], late.Issues);
        Assert.Empty(late.Facts);
        var overflow = await Profiled.RunAsync("refund.v1", "stale", scenario: (_, tape) =>
        {
            for (int i = 0; i < 64; i++) tape.Add(new("reply", 1, 1));
            Assert.Throws<FormatException>(() => tape.Add(new("closed", 1)));
            return Task.CompletedTask;
        });
        var full = Assert.Single(overflow.Results);
        Assert.Equal("Infrastructure Error", full.Outcome);
        Assert.Empty(full.Facts);
    }

    [Fact]
    public void ASearchHoldsOnlyObservedPairsInCatalogOrder()
    {
        var partial = Parse(Search("pairs-fixed-budget-1"));
        Assert.Equal("incomplete", partial.Verdict);
        Assert.Empty(partial.Findings);
        var stopped = Parse(Search("pairs-fixed-stopped"));
        Assert.Equal("incomplete", stopped.Verdict);
        Assert.Equal("Aborted", Assert.Single(Assert.Single(stopped.Runs).Results).Outcome);
        Assert.Empty(Parse(Search("empty-fixed")).Runs);
        Assert.Equal(["preserve", "change"], Parse(Search("pairs-broken")).Findings.Select(p => p.Case));

        void Forged(string message, Action<JsonNode, JsonArray, JsonArray> edit, string name = "pairs-broken")
        {
            var document = Search(name);
            edit(document, document["plans"]!.AsArray(), document["runs"]!.AsArray());
            Assert.Contains(message, Assert.Throws<FormatException>(() => Parse(document)).Message);
        }
        static JsonArray Copied(params JsonNode?[] items) => new([.. items.Select(n => n!.DeepClone())]);
        Forged("belongs to another case", (d, _, runs) => d["runs"] = Copied(runs[1], runs[0]));
        Forged("Inconsistent case catalog", (d, plans, _) => d["plans"] = Copied(plans[1], plans[0]));
        Forged("distinct policy.v1 transformations", (d, plans, _) => d["plans"] = Copied(plans[1], plans[1]));
        Forged("distinct policy.v1 transformations", (_, plans, _) => plans[0]!["case"] = "late");
        Forged("Invalid semantic search size", (d, plans, _) => d["plans"] = Copied(plans[0], plans[0], plans[0]));
        Forged("Invalid semantic search size", (d, _, _) => d["budget"] = 1);
        Forged("Missing candidate", (d, _, runs) => d["runs"] = Copied(runs[0]));
        Forged("Invalid semantic variant or budget", (d, _, _) => d["variant"] = "other");
        Forged("Invalid semantic search report", (d, _, _) => d["observed"] = 1);
        // Nothing follows a run that ended early: a later case is not spliced in.
        var second = Search("pairs-fixed")["runs"]![1];
        Forged("belongs to another case", (d, _, runs) => d["runs"] = Copied(runs[0], second), "pairs-fixed-stopped");
    }

    [Fact]
    public void SearchRunBudgetIgnoresWhitespaceButNotOuterBytes()
    {
        var limits = Vectors("semantic-search-budgets.json");
        int runLimit = limits["run_limit"]!.GetValue<int>();
        int searchLimit = limits["search_limit"]!.GetValue<int>();
        var json = File.ReadAllText(Profiled.Corpus("searches/pairs-fixed-budget-1.json"));
        var padded = json.Replace("\"runs\":[{", "\"runs\":[{" + new string(' ', limits["raw_padding"]!.GetValue<int>()));
        Assert.NotEqual(json, padded);
        Assert.Equal(json, SemanticSearch.Parse(Encoding.UTF8.GetBytes(padded)).ToJson());
        var doc = JsonNode.Parse(json)!;
        var run = doc["runs"]![0]!;
        run["variant"] = "";
        var length = Encoding.UTF8.GetByteCount(run.ToJsonString());
        run["variant"] = new string('a', runLimit - length);
        var atLimit = Assert.ThrowsAny<Exception>(() => SemanticSearch.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString())));
        Assert.DoesNotContain("record exceeds structural budget", atLimit.Message);
        run["variant"] = new string('a', runLimit - length + 1);
        Assert.Contains("record exceeds structural budget", Assert.Throws<FormatException>(
            () => SemanticSearch.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString()))).Message);
        run["variant"] = new string('é', limits["non_ascii_count"]!.GetValue<int>());
        Assert.Contains("record exceeds structural budget", Assert.Throws<FormatException>(
            () => SemanticSearch.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString()))).Message);
        var tooLarge = json + new string(' ', searchLimit);
        Assert.Contains("search exceeds structural budget", Assert.Throws<FormatException>(
            () => SemanticSearch.Parse(Encoding.UTF8.GetBytes(tooLarge))).Message);
    }

    [Theory]
    [InlineData("profile", "\"refund.v2\"")]
    [InlineData("trials", "5")]
    [InlineData("case", "\"private\"")]
    [InlineData("seed", "1.0")]
    [InlineData("apiVersion", "\"perturb.dev/v1\"")]
    [InlineData("extra", "1")]
    public void APlanOf1xIsStillRead(string field, string value)
    {
        // perturb migrate takes it; the plan is the design that its run recorded.
        var bytes = File.ReadAllBytes(Profiled.Corpus("definitions/refund.json"));
        Assert.Equal(Profiled.Frozen("refund-stale-broken").Design, SemanticPlan.Parse(bytes));
        var forged = JsonNode.Parse(bytes)!;
        forged[field] = JsonNode.Parse(value);
        Refused(() => SemanticPlan.Parse(Encoding.UTF8.GetBytes(forged.ToJsonString())));
    }
}

/// <summary>
/// The files of conformance/corpus/v2 through the command line: replay and verify-search print what 1.20's semantic
/// verify and semantic verify-search did. They print to the process's streams, so these tests run alone.
/// </summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class FrozenSemanticTests
{
    private static JsonObject Lines() => JsonNode.Parse(
        File.ReadAllBytes(Path.Combine(Profiled.Root, "conformance", "semantic-lines.json")))!["files"]!.AsObject();

    public static TheoryData<string> Names()
    {
        var data = new TheoryData<string>();
        foreach (var (name, _) in Lines()) data.Add(name);
        return data;
    }

    [Theory]
    [MemberData(nameof(Names))]
    public async Task AFrozenFileKeepsItsBytesAndItsLines(string name)
    {
        string path = Profiled.Corpus(name);
        bool search = name.StartsWith("searches/", StringComparison.Ordinal);
        var data = File.ReadAllBytes(path);
        Assert.Equal(Encoding.UTF8.GetString(data),
            search ? SemanticSearch.Parse(data).ToJson() : SemanticRun.Parse(data).ToJson());
        await Prints(name, search ? "verify-search" : "replay", path);
    }

    // Whitespace is not evidence: a run past a design's limit and a search past a run's are read whole.
    [Theory]
    [InlineData("replay", "records/refund-stale-broken.json", 70_000)]
    [InlineData("verify-search", "searches/pairs-broken.json", SemanticRun.ByteLimit)]
    public async Task APaddedFileIsReadWhole(string command, string name, int padding)
    {
        string path = Path.Combine(Directory.CreateTempSubdirectory("perturb-padded-").FullName, "padded.json");
        try
        {
            File.WriteAllText(path, new string(' ', padding) + File.ReadAllText(Profiled.Corpus(name)));
            await Prints(name, command, path);
        }
        finally { Directory.Delete(Path.GetDirectoryName(path)!, recursive: true); }
    }

    private static async Task Prints(string name, string command, string path)
    {
        var (output, error) = (new StringWriter(), new StringWriter());
        var (stdout, stderr) = (Console.Out, Console.Error);
        Console.SetOut(output);
        Console.SetError(error);
        int code;
        try { code = await Commands.ExecuteAsync([command, path]); }
        finally
        {
            Console.SetOut(stdout);
            Console.SetError(stderr);
        }
        var expected = Lines()[name]!;
        Assert.Equal((expected["exit"]!.GetValue<int>(), ""), (code, error.ToString()));
        Assert.Equal(expected["lines"]!.AsArray().Select(l => l!.GetValue<string>()),
            output.ToString().ReplaceLineEndings("\n").TrimEnd('\n').Split('\n'));
    }

    [Fact]
    public void TheV2CorpusIsWhole()
    {
        // 65 shared cases, 9 runs that are longer or ended early, 15 of a proposal host and 8 searches, from 4 plans;
        // each file has its lines.
        string[] Files(string kind) => [.. Directory.GetFiles(Profiled.Corpus(kind)).Select(p => $"{kind}/{Path.GetFileName(p)}")];
        Assert.Equal((4, 89, 8), (Files("definitions").Length, Files("records").Length, Files("searches").Length));
        Assert.Equal(Files("records").Concat(Files("searches")).Order(StringComparer.Ordinal),
            Lines().Select(l => l.Key).Order(StringComparer.Ordinal));
    }
}
