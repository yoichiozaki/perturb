using System.Text.Json.Nodes;
using Xunit;
using static Perturb.Tests.HarnessTests;

namespace Perturb.Tests;

/// <summary>
/// The host command line a team runs on its own harness (#73, ADR 0057), as test_host.py runs the Python one: the
/// shared arguments of conformance/host.json, then each command on the shop harness's cases.
/// </summary>
[Collection(nameof(Harnesses))]
public sealed class HostTests
{
    private static readonly JsonNode Vectors = JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "host.json")))!;

    private static readonly string[] Variants = [.. Vectors["variants"]!.AsArray().Select(v => (string)v!)];

    private static Harness<Shop, Clerk> Factory(string variant) => Cased(retries: variant == "naive");

    // A harness whose searches can be resumed: each variant is a workload of its own.
    private static Harness<Shop, Clerk> Stated(string variant) =>
        Cased(retries: variant == "naive", workload: $"agent-1/{variant}");

    private static async Task<(int Code, string Out, string Err)> HostAsync(params object[] args) =>
        await HostAsync(Factory, args);

    private static async Task<(int Code, string Out, string Err)> HostAsync(Func<string, Harness<Shop, Clerk>> build,
        params object[] args)
    {
        using StringWriter output = new() { NewLine = "\n" }, error = new() { NewLine = "\n" };
        int code = await PerturbHost.ExecuteAsync([.. args.Select(a => a.ToString()!)], build, Variants, output, error);
        return (code, output.ToString(), error.ToString());
    }

    private static string Repository(params string[] parts)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine([directory.FullName, .. parts]);
            if (Path.Exists(path)) return path;
        }
        throw new FileNotFoundException(Path.Combine(parts));
    }

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "perturb-host-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var c in Vectors["cases"]!.AsArray()) data.Add((string)c!["name"]!);
        return data;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task TheHostReadsTheSharedArguments(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(x => (string)x!["name"]! == name)!;
        string[] args = [.. c["args"]!.AsArray().Select(a => (string)a!)];
        var (code, output, error) = await HostAsync(args);
        Assert.True((int)c["exit"]! == code, $"{code}\n{output}\n{error}");
        if (c["stdout"] is { } stdout) Assert.Contains((string)stdout!, output);
        if (c["error"] is { } text) Assert.Contains((string)text!, error);
        if (c["parser"] is { } parser)
            Assert.Equal($"{(string)parser!}: error: {(string)c["error"]!}", error.TrimEnd('\n').Split('\n')[^1]);
    }

    [Fact]
    public async Task ExploreWritesAFolderPerCaseAndReportsProgress()
    {
        string folder = Folder();
        try
        {
            string found = Path.Combine(folder, "found");
            var (code, output, error) = await HostAsync("explore", "--out", found);
            Assert.Equal(1, code);
            Assert.StartsWith("Perturb explored 2 cases of shop (naive): violation.\n", output);
            Assert.EndsWith($"{found}\n", output);
            foreach (string name in new[] { "charge", "again" })
            {
                Assert.True(File.Exists(Path.Combine(found, name, "explore.json")));
                Assert.True(File.Exists(Path.Combine(found, name, "finding-1.json")));
            }
            Assert.False(File.Exists(Path.Combine(found, "explore.json")));
            // A line for every tenth candidate of each case, on standard error.
            Assert.Contains("perturb-host: charge: 10 candidates\n", error);
            Assert.Contains("perturb-host: again: 10 candidates\n", error);
            Assert.DoesNotContain("perturb-host: charge: 1 candidates", error);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ExploreSearchesOnlyTheNamedCasesWithTheManifest()
    {
        string folder = Folder();
        try
        {
            var (code, _, error) = await HostAsync("explore", "--case", "again", "--variant", "fixed", "--manifest",
                "model=scripted", "--minutes", "5", "--out", folder);
            Assert.True(code == 0, error);
            Assert.Equal(["again"], Directory.GetFileSystemEntries(folder).Select(Path.GetFileName));
            var written = JsonNode.Parse(File.ReadAllBytes(Path.Combine(folder, "again", "explore.json")))!;
            Assert.Equal("scripted", (string?)written["manifest"]!["model"]);
            Assert.Contains("perturb-host: again: 10 candidates, ", error);
            Assert.Contains(" minutes left\n", error);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task TheHostBoundsProposalsInEachSearchCommand()
    {
        string folder = Folder();
        try
        {
            string cut = Path.Combine(folder, "cut"), baseline = Path.Combine(folder, "base"), gate = Path.Combine(folder, "gate");
            string[] one = ["--case", "again", "--variant", "fixed"];
            string[] small = [.. one, "--work", "1"];
            var (code, text, _) = await HostAsync(["explore", .. small, "--out", cut]);
            Assert.Equal(3, code);
            Assert.Contains("the proposal budget ran out", text);
            var found = Exploration.Parse(File.ReadAllBytes(Path.Combine(cut, "again", "explore.json")));
            Assert.Equal((1, "work"), (found.Work, found.Halt));
            Assert.Equal(3, (await HostAsync(["accept", .. small, "--baseline", baseline])).Code);
            Assert.False(Directory.Exists(baseline));
            Assert.Equal(0, (await HostAsync(["accept", .. one, "--baseline", baseline])).Code);
            Assert.Equal(3, (await HostAsync(["gate", .. small, "--baseline", baseline, "--out", gate])).Code);
            var change = JsonNode.Parse(File.ReadAllBytes(Path.Combine(gate, "changes", "again", "changes.json")))!;
            Assert.Equal((1, "work"), ((int)change["after"]!["work"]!, (string?)change["after"]!["halt"]));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task SearchesRunInParallelAndOnlyExploreAndAcceptResumeACut()
    {
        string folder = Folder();
        try
        {
            string At(string name) => Path.Combine(folder, name);
            byte[] Record(params string[] parts) => File.ReadAllBytes(Path.Combine([folder, .. parts, "again", "explore.json"]));
            string[] one = ["--case", "again", "--variant", "fixed"];
            var (code, _, error) = await HostAsync(Stated, (string[])["explore", .. one, "--out", At("serial")]);
            Assert.True(code == 0, error);
            (code, _, error) = await HostAsync(Stated, (string[])["explore", .. one, "--parallel", "4", "--out", At("parallel")]);
            Assert.True(code == 0, error);
            Assert.Equal(Record("serial"), Record("parallel"));
            (code, _, error) = await HostAsync(Stated, (string[])["explore", .. one, "--budget", "3", "--parallel", "2", "--out", At("cut")]);
            Assert.True(code == 3, error);
            Assert.Equal(3, Exploration.Parse(Record("cut")).Candidates.Count);

            string[] resume = [.. one, "--parallel", "4", "--resume", Path.Combine(At("cut"), "again", "explore.json")];
            (code, _, error) = await HostAsync(Stated, (string[])["explore", .. resume, "--out", At("resumed")]);
            Assert.True(code == 0, error);
            Assert.Equal(Record("serial"), Record("resumed"));
            (code, _, error) = await HostAsync(Stated, (string[])["accept", .. resume, "--baseline", At("baseline")]);
            Assert.True(code == 0, error);
            Assert.Equal(Record("serial"), Record("baseline"));
            (code, _, error) = await HostAsync(Stated, (string[])["gate", .. one, "--parallel", "4", "--baseline", At("baseline"), "--out", At("gate")]);
            Assert.True(code == 0, error);
            Assert.Equal(Record("serial"), Record("gate", "search"));

            // An equal record alone could be a fresh search; a refused mismatch shows that each command read the cut.
            foreach (string[] command in new string[][]
            {
                ["explore", "--out", At("refused")],
                ["accept", "--baseline", At("refused")],
            })
            {
                (code, _, error) = await HostAsync(Stated, (string[])[.. command, .. resume, "--depth", "1"]);
                Assert.Equal(2, code);
                Assert.Contains("The resume depth differs", error);
                Assert.False(Path.Exists(At("refused")));
            }

            // A gate refuses even a matching search: its arms may be those of an earlier agent, or the baseline's own.
            foreach (string source in new[] { "cut", "baseline" })
            {
                (code, _, error) = await HostAsync(Stated, (string[])["gate", .. one, "--baseline", At("baseline"), "--resume",
                    Path.Combine(At(source), "again", "explore.json"), "--out", At("refused")]);
                Assert.Equal(2, code);
                Assert.Contains("perturb-host: error: unrecognized arguments: --resume ", error);
                Assert.False(Path.Exists(At("refused")));
            }
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task TheHostRefusesInvalidParallelAndResume()
    {
        string folder = Folder();
        try
        {
            string cut = Path.Combine(folder, "cut"), rejected = Path.Combine(folder, "rejected");
            Assert.Equal(3, (await HostAsync(Stated, "explore", "--case", "again", "--variant", "fixed", "--budget",
                "3", "--out", cut)).Code);
            string saved = Path.Combine(cut, "again", "explore.json"), forged = Path.Combine(folder, "forged.json");
            var record = JsonNode.Parse(File.ReadAllBytes(saved))!;
            record["complete"] = true;
            File.WriteAllText(forged, record.ToJsonString());
            string[] again = ["--case", "again", "--variant", "fixed"];
            foreach (var (args, message) in new (string[], string)[]
            {
                (["--parallel", "0"], "parallel must be from 1 to 64"),
                (["--parallel", "65"], "parallel must be from 1 to 64"),
                (["--parallel", "99999999999999999999"], "parallel must be from 1 to 64"),
                (["--parallel", "two"], "argument --parallel: invalid integer: 'two'"),
                (["--parallel", "2", "--parallel", "2"], "option --parallel specified more than once"),
                (["--resume"], "argument --resume: expected one argument"),
                (["--resume", saved, "--resume", saved], "option --resume specified more than once"),
                (["--variant", "fixed", "--resume", saved], "Resume needs exactly one selected case"),
                (["--case", "charge", .. again, "--resume", saved], "Resume needs exactly one selected case"),
                (["--case", "charge", "--variant", "fixed", "--resume", saved], "entries differ: harness.prompt"),
                (["--case", "again", "--variant", "naive", "--resume", saved], "entries differ: harness.workload"),
                ([.. again, "--manifest", "model=other", "--resume", saved], "entries differ: model"),
                ([.. again, "--manifest", "harness.workload=x", "--resume", saved], "harness.workload"),
                ([.. again, "--depth", "1", "--resume", saved], "The resume depth differs"),
                ([.. again, "--budget", "2", "--resume", saved], "The resume budget is below"),
                ([.. again, "--resume", Path.Combine(folder, "missing.json")], "missing.json"),
                ([.. again, "--resume", forged], "perturb-host: "),
            })
            {
                var (code, output, error) = await HostAsync(Stated, (string[])["explore", .. args, "--out", rejected]);
                Assert.True(code == 2, $"{string.Join(' ', args)}: {code}\n{output}\n{error}");
                Assert.Contains(message, error);
                Assert.False(Path.Exists(rejected));
            }
            var (refused, _, needed) = await HostAsync((string[])["explore", .. again, "--resume", saved, "--out", rejected]);
            Assert.Equal(2, refused);
            Assert.Contains("Resume needs the harness's workload", needed);
            Assert.False(Path.Exists(rejected));
            foreach (string option in new[] { "--parallel", "--resume" })
            {
                var (code, _, error) = await HostAsync("capabilities", option, "1");
                Assert.Equal(2, code);
                Assert.Contains($"unrecognized arguments: {option}", error);
            }
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AcceptWritesACompleteSearchAsTheBaseline()
    {
        string folder = Folder();
        try
        {
            string baseline = Path.Combine(folder, "baseline");
            // Known findings are accepted too: the gate fails only on a new one.
            var (code, output, _) = await HostAsync("accept", "--baseline", baseline);
            Assert.Equal(0, code);
            Assert.EndsWith($"Accepted: {baseline}\n", output);
            Assert.True(File.Exists(Path.Combine(baseline, "again", "finding-1.json")));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AcceptRefusesAnIncompleteSearch()
    {
        string folder = Folder();
        try
        {
            string baseline = Path.Combine(folder, "baseline");
            var (code, output, _) = await HostAsync("accept", "--baseline", baseline, "--budget", "1");
            Assert.Equal(3, code);
            Assert.EndsWith($"Not accepted: the search is not complete, so nothing was written to {baseline}.\n",
                output);
            Assert.False(Path.Exists(baseline));
            string stop = Path.Combine(folder, "stop");
            File.WriteAllText(stop, "");
            (code, output, _) = await HostAsync("accept", "--baseline", baseline, "--stop-file", stop);
            Assert.Equal(3, code);
            Assert.Contains("the search was stopped before the control finished", output);
            Assert.False(Path.Exists(baseline));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AcceptRefusesAFailedControlAsAViolation()
    {
        string folder = Folder();
        try
        {
            string baseline = Path.Combine(folder, "b");
            var (code, output, _) = await HostAsync(_ => Cased(raising: true), "accept", "--baseline", baseline);
            Assert.Equal(1, code);
            Assert.Contains("the agent did not pass without faults", output);
            Assert.False(Path.Exists(baseline));
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task TheGateComparesEachCaseWithTheBaseline()
    {
        string folder = Folder();
        string? previous = Environment.GetEnvironmentVariable("GITHUB_STEP_SUMMARY");
        try
        {
            string baseline = Path.Combine(folder, "baseline");
            Assert.Equal(0, (await HostAsync("accept", "--baseline", baseline, "--variant", "fixed")).Code);
            string summary = Path.Combine(folder, "summary.md");
            File.WriteAllText(summary, "# Job\n");
            Environment.SetEnvironmentVariable("GITHUB_STEP_SUMMARY", summary);
            string gate = Path.Combine(folder, "gate");
            var (code, output, _) = await HostAsync("gate", "--baseline", baseline, "--out", gate);
            Assert.Equal(1, code);
            string[] lines = output.TrimEnd('\n').Split('\n');
            Assert.Equal("charge fixed to naive: violation; 1 new, 0 persisting, 0 moved, 0 masked, 0 unsearched, " +
                "0 fixed, 0 unresolved, 0 lost", lines[0]);
            Assert.Contains("  new finding-1: response_loss on charge #1 by shop (before: passed): ", output);
            Assert.Equal(Path.Combine(gate, "changes"), lines[^1]);
            foreach (string name in new[] { "charge", "again" })
            {
                Assert.True(File.Exists(Path.Combine(gate, "search", name, "explore.json")));
                Assert.True(File.Exists(Path.Combine(gate, "changes", name, "changes.json")));
            }
            string published = File.ReadAllText(summary);
            Assert.StartsWith("# Job\n## Perturb gate: shop naive: violation\n\n```text\ncharge fixed to naive",
                published);
            Assert.EndsWith("```\n\n", published);
            // The fixed agent against its own baseline: nothing new.
            (code, output, _) = await HostAsync("gate", "--baseline", baseline, "--variant", "fixed", "--out", gate);
            Assert.True(code == 0, output);
        }
        finally
        {
            Environment.SetEnvironmentVariable("GITHUB_STEP_SUMMARY", previous);
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task TheGateRefusesABaselineThatDoesNotMatchTheCases()
    {
        string folder = Folder();
        try
        {
            string baseline = Path.Combine(folder, "baseline"), gate = Path.Combine(folder, "gate");
            await HostAsync("accept", "--baseline", baseline, "--case", "charge");
            var (code, output, error) = await HostAsync("gate", "--baseline", baseline, "--out", gate);
            Assert.Equal(2, code);
            Assert.Contains($"The baseline {baseline} has no search of case 'again'; run accept", error);
            Assert.False(Path.Exists(gate));
            // Only the named case is compared, once however often it is named.
            (_, output, _) = await HostAsync("gate", "--baseline", baseline, "--case", "charge", "--case", "charge",
                "--out", gate);
            Assert.StartsWith("charge naive to naive: ", output);
            Assert.Single(output.Split('\n'), line => line.StartsWith("charge ", StringComparison.Ordinal));
            Directory.CreateDirectory(Path.Combine(baseline, "refund"));
            File.Copy(Path.Combine(baseline, "charge", "explore.json"), Path.Combine(baseline, "refund", "explore.json"));
            (code, _, error) = await HostAsync("gate", "--baseline", baseline, "--case", "charge",
                "--out", Path.Combine(folder, "unused"));
            Assert.Equal(2, code);
            Assert.Contains("The baseline holds case 'refund', which the harness does not state", error);
            File.WriteAllText(Path.Combine(baseline, "explore.json"), "{}");
            (code, _, error) = await HostAsync("accept", "--baseline", baseline);
            Assert.Equal(2, code);
            Assert.Contains("holds explore.json; a baseline holds one folder per case", error);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task ReproduceRunsAFindingWithItsCasePrompt()
    {
        string folder = Folder();
        try
        {
            string found = Path.Combine(folder, "found"), output = Path.Combine(folder, "out");
            await HostAsync("explore", "--case", "again", "--out", found);
            string finding = Path.Combine(found, "again", "finding-1.json");
            var named = JsonNode.Parse(File.ReadAllBytes(finding))!;
            Assert.Equal("again-finding-1", (string?)named["name"]);
            var (code, printed, _) = await HostAsync("reproduce", finding, "--out", output);
            Assert.Equal(1, code);
            Assert.StartsWith("shop naive: violation\n", printed);
            Assert.True(File.Exists(Path.Combine(output, "run.json")));
            (code, printed, _) = await HostAsync("reproduce", finding, "--variant", "fixed", "--out", output);
            Assert.Equal((0, "shop fixed: passed"), (code, printed.Split('\n')[0]));
            named["name"] = "refund-finding-1";
            string other = Path.Combine(folder, "other.json");
            File.WriteAllText(other, named.ToJsonString());
            (code, _, var error) = await HostAsync("reproduce", other);
            Assert.Equal(2, code);
            Assert.Contains("names no case of this harness; its cases are charge, again", error);
            // A definition is read as the command line reads one: at most 64 KiB.
            string big = Path.Combine(folder, "big.json");
            File.WriteAllText(big, new string(' ', 65536) + "{}");
            (code, _, error) = await HostAsync("reproduce", big);
            Assert.Equal(2, code);
            Assert.Contains("big.json exceeds 64 KiB", error);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    [Fact]
    public async Task AHostNeedsCasesAndDistinctVariants()
    {
        var (code, _, error) = await HostAsync(_ => Build(), "explore");
        Assert.Equal(2, code);
        Assert.Contains("The harness states no case", error);
        // Capabilities need no case.
        Assert.Equal(0, (await HostAsync(_ => Build(), "capabilities")).Code);
        using var sink = new StringWriter();
        foreach (var (variants, message) in new (string[], string)[]
        {
            ([], "Give the host's variants"),
            (["main", "main"], "named twice"),
            (["Main branch"], "label"),
        })
        {
            var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
                PerturbHost.ExecuteAsync(["capabilities"], Factory, variants, sink, sink));
            Assert.Contains(message, refused.Message);
        }
    }
}
