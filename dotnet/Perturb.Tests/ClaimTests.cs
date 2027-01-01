using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Output folders (#57): each command claims its folder before it runs or reads anything, with the shared cases of
/// conformance/claims.json. The commands' messages are read from the process's error stream, so these tests run alone.
/// </summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class ClaimTests : IDisposable
{
    private const string V1 = "{\"apiVersion\":\"perturb.dev/v1\"}";
    private const string V2 = "{\"apiVersion\":\"perturb.dev/v2\"}";
    private readonly string root = Directory.CreateTempSubdirectory("perturb-claim-").FullName;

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

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var item in JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "claims.json")))!["cases"]!
            .AsArray())
            data.Add(item!["name"]!.GetValue<string>());
        return data;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public void ClaimFollowsTheSharedCases(string name)
    {
        var item = JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "claims.json")))!["cases"]!.AsArray()
            .Single(c => c!["name"]!.GetValue<string>() == name)!;
        string folder = Path.Combine(root, "out");
        Directory.CreateDirectory(folder);
        foreach (var file in item["files"]!.AsArray())
        {
            string path = Path.Combine(folder, file!["name"]!.GetValue<string>());
            if (file["folder"] is not null) Directory.CreateDirectory(path);
            else if (file["base64"] is { } bytes) File.WriteAllBytes(path, Convert.FromBase64String(bytes.GetValue<string>()));
            else
                File.WriteAllBytes(path, Encoding.UTF8.GetBytes(
                    file["text"]!.GetValue<string>() + new string(' ', file["pad"]?.GetValue<int>() ?? 0)));
        }
        string output = item["output"]!.GetValue<string>();
        if (item["refused"] is not { } refused)
        {
            Reports.Claim(folder, output);
            return;
        }
        var error = Assert.Throws<ArgumentException>(() => Reports.Claim(folder, output));
        string noun = output == "semantic" ? "semantic result" : output;
        Assert.Equal($"{folder} holds {refused.GetValue<string>()}; write the {noun} to another folder. (Parameter 'directory')",
            error.Message);
    }

    [Fact]
    public void ClaimRefusesAnUnknownOutput() =>
        Assert.Equal("output", Assert.Throws<ArgumentException>(() => Reports.Claim(root, "stats")).ParamName);

    private static Dictionary<string, string> Snapshot(string folder) =>
        Directory.GetFiles(folder, "*", SearchOption.AllDirectories).Order(StringComparer.Ordinal)
            .ToDictionary(p => Path.GetRelativePath(folder, p), File.ReadAllText);

    private static async Task<(int Code, string Error)> Perturb(params string[] args)
    {
        var error = new StringWriter();
        var console = Console.Error;
        Console.SetError(error);
        try { return (await Commands.ExecuteAsync(args), error.ToString()); }
        finally { Console.SetError(console); }
    }

    [Theory]
    [InlineData("explore.json", "{}", "run,{missing}", "holds explore.json; write the report")]
    [InlineData("run.json", V2, "report,{missing}", "holds a semantic run.json; write the report")]
    [InlineData("explore.json", "{}", "compare,{missing},{missing}", "holds explore.json; write the report")]
    [InlineData("run.json", V1, "explore,{missing}", "holds run.json; write the exploration")]
    [InlineData("explore.json", V2, "explore,{missing}", "holds a semantic explore.json; write the exploration")]
    [InlineData("run.json", V1, "pool,{missing}", "holds a run record; write the pool")]
    [InlineData("pool.json", "{}", "compare-search,{missing},{missing}", "holds pool.json; write the comparison")]
    [InlineData("run.json", V1, "semantic,run,{missing}", "holds run.json of another command; write the semantic result")]
    [InlineData("explore.json", V1, "semantic,explore,{missing}",
        "holds explore.json of another command; write the semantic result")]
    public async Task ACommandRefusesItsFolderBeforeReadingAnything(string held, string content, string command,
        string message)
    {
        string folder = Path.Combine(root, "out");
        Directory.CreateDirectory(folder);
        File.WriteAllText(Path.Combine(folder, held), content);
        File.WriteAllText(Path.Combine(folder, "notes.txt"), "mine");
        var before = Snapshot(folder);
        string missing = Path.Combine(root, "missing.json");
        string[] args = [.. command.Split(',').Select(a => a == "{missing}" ? missing : a), "--out", folder];
        var (code, error) = await Perturb(args);
        Assert.Equal(2, code);
        // The missing input was never read: the folder's message comes first.
        Assert.Equal($"perturb: {folder} {message} to another folder.", error.Trim());
        Assert.Equal(before, Snapshot(folder));
    }

    [Fact]
    public async Task ADryRunClaimsNoFolder()
    {
        string folder = Path.Combine(root, "out");
        Directory.CreateDirectory(folder);
        File.WriteAllText(Path.Combine(folder, "explore.json"), "{}");
        var (code, error) = await Perturb("run", Repository("experiments", "refund.json"), "--dry-run", "--out", folder);
        Assert.True(code == 0, error);
    }

    [Fact]
    public async Task OrdinaryAndSemanticResultsNeverTouchEachOther()
    {
        string semantic = Path.Combine(root, "semantic"), sample = Repository("experiments", "semantic", "refund.json");
        var (code, error) = await Perturb("semantic", "run", sample, "--out", semantic);
        Assert.True(code is 0 or 1, error);
        File.WriteAllText(Path.Combine(semantic, "notes.txt"), "mine");
        var kept = Snapshot(semantic);
        string refund = Repository("experiments", "refund.json");
        foreach (var (command, message) in new[]
        {
            ("run", "holds a semantic run.json; write the report"),
            ("explore", "holds run.json; write the exploration")
        })
        {
            (code, error) = await Perturb(command, refund, "--out", semantic);
            Assert.Equal(2, code);
            Assert.Contains($"{message} to another folder.", error);
            Assert.Equal(kept, Snapshot(semantic));
        }

        string ordinary = Path.Combine(root, "ordinary");
        (code, error) = await Perturb("explore", refund, "--variant", "broken", "--out", ordinary);
        Assert.True(code == 1, error);
        File.WriteAllText(Path.Combine(ordinary, "finding-3.json"), "{}");
        File.WriteAllText(Path.Combine(ordinary, "notes.txt"), "mine");
        kept = Snapshot(ordinary);
        foreach (var action in new[] { "run", "explore" })
        {
            (code, error) = await Perturb("semantic", action, sample, "--out", ordinary);
            Assert.Equal(2, code);
            Assert.Contains("holds explore.json of another command", error);
            Assert.Equal(kept, Snapshot(ordinary));
        }
    }

    [Fact]
    public async Task ASemanticResultRemovesEveryFindingOfItsEarlierSearch()
    {
        string folder = Path.Combine(root, "out");
        Directory.CreateDirectory(folder);
        File.WriteAllText(Path.Combine(folder, "explore.json"), V2);
        foreach (var name in new[] { "finding-1.json", "finding-3.json", "finding-12.json", "finding-x.json" })
            File.WriteAllText(Path.Combine(folder, name), "{}");
        var (code, error) = await Perturb("semantic", "run", Repository("experiments", "semantic", "refund.json"),
            "--out", folder);
        Assert.True(code is 0 or 1, error);
        Assert.Equal(["finding-x.json", "report.html", "run.json"],
            Directory.GetFiles(folder).Select(Path.GetFileName).Order(StringComparer.Ordinal));
    }

    private static readonly Action<string, string, Action<string, string>, Action<int>, bool> Replace =
        typeof(Reports).GetMethod("Replace", BindingFlags.NonPublic | BindingFlags.Static,
                [typeof(string), typeof(string), typeof(Action<string, string>), typeof(Action<int>), typeof(bool)])!
            .CreateDelegate<Action<string, string, Action<string, string>, Action<int>, bool>>();

    private static readonly int[] ReplaceWaits = (int[])typeof(Reports)
        .GetField("ReplaceWaits", BindingFlags.NonPublic | BindingFlags.Static)!.GetValue(null)!;

    private static readonly Action<string, List<(string Name, string Content)>, IReadOnlyList<string>?> Publish =
        typeof(Reports).GetMethod("Publish", BindingFlags.NonPublic | BindingFlags.Static)!
            .CreateDelegate<Action<string, List<(string Name, string Content)>, IReadOnlyList<string>?>>();

    // A virus scanner or an indexer may hold a new file for a moment, and Windows then refuses to replace it. Each
    // refusal waits longer; a hold that outlasts the waits, or any other error, fails.
    [Fact]
    public void AReplaceWaitsOutABriefHoldOnWindows()
    {
        static (bool Failed, int Calls, List<int> Waits) Attempt(int times, bool windows, Func<Exception> error)
        {
            int calls = 0;
            var waits = new List<int>();
            try
            {
                Replace("a", "b", (_, _) =>
                {
                    if (++calls <= times) throw error();
                }, waits.Add, windows);
            }
            catch (Exception)
            {
                return (true, calls, waits);
            }
            return (false, calls, waits);
        }

        Func<Exception> shared = () => new IOException("shared", unchecked((int)0x80070020));
        Func<Exception> denied = () => new UnauthorizedAccessException("denied");
        var brief = Attempt(2, true, shared);
        Assert.Equal((false, 3), (brief.Failed, brief.Calls));
        Assert.Equal([10, 20], brief.Waits);
        var held = Attempt(99, true, denied);
        Assert.Equal((true, 8), (held.Failed, held.Calls));
        Assert.Equal(ReplaceWaits, held.Waits);
        var missing = Attempt(1, true, () => new IOException("missing", unchecked((int)0x80070002)));
        Assert.Equal((true, 1, 0), (missing.Failed, missing.Calls, missing.Waits.Count));
        // Elsewhere nothing holds a file this way, so the first refusal is final.
        var elsewhere = Attempt(1, false, shared);
        Assert.Equal((true, 1, 0), (elsewhere.Failed, elsewhere.Calls, elsewhere.Waits.Count));
    }

    [Fact]
    public void AReportReplacesAFileThatAnotherHandleHoldsForAMoment()
    {
        if (!OperatingSystem.IsWindows()) return;
        string folder = Path.Combine(root, "out");
        Directory.CreateDirectory(folder);
        string target = Path.Combine(folder, "run.json");
        File.WriteAllText(target, "old");
        // Without FileShare.Delete, as such a scanner opens a file.
        var handle = new FileStream(target, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        var release = new Thread(() =>
        {
            Thread.Sleep(100);
            handle.Dispose();
        });
        release.Start();
        try
        {
            Publish(folder, [("run.json", "new")], null);
        }
        finally
        {
            release.Join();
            handle.Dispose();
        }
        Assert.Equal("new", File.ReadAllText(target));
        Assert.Equal(["run.json"], Directory.GetFiles(folder).Select(Path.GetFileName));
    }
}
