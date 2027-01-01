using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// <c>perturb migrate</c> (ADR 0083) with the shared cases of conformance/migrate.json, through the command line. The
/// commands print to the process's streams, so these tests run alone.
/// </summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class MigrationTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory("perturb-migrate-").FullName;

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

    private static JsonNode Vectors() => JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "migrate.json")))!;

    private static IEnumerable<JsonNode> Migrating() =>
        Vectors()["cases"]!.AsArray().Select(c => c!).Where(c => c["refused"] is null);

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var item in Vectors()["cases"]!.AsArray()) data.Add(item!["name"]!.GetValue<string>());
        return data;
    }

    private static async Task<(int Code, string[] Output, string Error)> Perturb(params string[] args)
    {
        var (output, error) = (new StringWriter(), new StringWriter());
        var (stdout, stderr) = (Console.Out, Console.Error);
        Console.SetOut(output);
        Console.SetError(error);
        try
        {
            int code = await Commands.ExecuteAsync(args);
            return (code, output.ToString().Split(Environment.NewLine, StringSplitOptions.RemoveEmptyEntries), error.ToString());
        }
        finally
        {
            Console.SetOut(stdout);
            Console.SetError(stderr);
        }
    }

    [Fact]
    public void TheVectorsTargetThisContract() =>
        Assert.Equal(Experiment.V3, Vectors()["target"]!.GetValue<string>());

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task MigrateAsTheConformanceFileSays(string name)
    {
        var item = Vectors()["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!;
        string input = Path.Combine(root, "in.json"), output = Path.Combine(root, "out.json");
        File.WriteAllText(input, item["input"]!.ToJsonString());
        var (code, lines, error) = await Perturb("migrate", input, "--out", output);
        if (item["refused"] is not null)
        {
            Assert.Equal(2, code);
            Assert.Contains(item["error"]?.GetValue<string>() ?? "", error, StringComparison.Ordinal);
            Assert.False(File.Exists(output));
            return;
        }
        Assert.True(code == 0, error);
        string head = item["current"]!.GetValue<bool>()
            ? $"Current: {input}, copied to {output}"
            : $"Migrated: {input} ({item["source"]!.GetValue<string>()}) to {output}";
        string[] changes = [.. item["changes"]!.AsArray().Select(c => $"  {c!.GetValue<string>()}")];
        Assert.Equal([head, .. changes], lines);
        // The written text, keys in order.
        Assert.Equal(item["output"]!.ToJsonString(), JsonNode.Parse(File.ReadAllText(output))!.ToJsonString());
        Assert.Equal(
            item["output"]!.ToJsonString(new() { WriteIndented = true, NewLine = Environment.NewLine }),
            File.ReadAllText(output));
        // Migrating the result changes nothing more.
        var (again, current, _) = await Perturb("migrate", output, "--check");
        Assert.Equal(0, again);
        Assert.Equal([$"Current: {output}"], current);
    }

    private string Folder()
    {
        string folder = Path.Combine(root, "in");
        Directory.CreateDirectory(folder);
        int n = 0;
        foreach (var item in Migrating())
            File.WriteAllText(Path.Combine(folder, $"{n++:00}.json"), item["input"]!.ToJsonString());
        return folder;
    }

    private static Dictionary<string, string> Snapshot(string folder) =>
        Directory.GetFiles(folder).ToDictionary(file => Path.GetFileName(file), File.ReadAllText);

    [Fact]
    public async Task AFindingOfThePreviewReproducesOnceMigrated()
    {
        // Perturb 1.20 wrote a harness's finding as perturb.dev/v3alpha1, with no sampling.
        var (_, document) = await HarnessTests.LostReplyAsync(root);
        document["apiVersion"] = "perturb.dev/v3alpha1";
        Assert.True(document.Remove("sampling"));
        string path = HarnessTests.Saved(root, document, "preview.json");
        var refused = await Assert.ThrowsAsync<FormatException>(() =>
            HarnessTests.Build().ReproduceAsync(path, "Charge order o-1"));
        Assert.Equal("perturb.dev/v3alpha1 was a preview of perturb.dev/v3: run perturb migrate on this definition " +
            "to write it in perturb.dev/v3", refused.Message);
        Assert.Equal(0, (await Perturb("migrate", path)).Code);
        Assert.Equal("violation", (await HarnessTests.Build().ReproduceAsync(path, "Charge order o-1")).Verdict);
        (await HarnessTests.Build(retries: false).ReproduceAsync(path, "Charge order o-1")).AssertPassed();
    }

    [Fact]
    public async Task CheckWritesNothingAndExits1WhenADefinitionWouldChange()
    {
        string folder = Folder();
        var before = Snapshot(folder);
        var (code, lines, error) = await Perturb("migrate", folder, "--check");
        Assert.True(code == 1, error);
        Assert.Equal(before, Snapshot(folder));
        var expected = Migrating().SelectMany((item, n) =>
        {
            string file = Path.Combine(folder, $"{n:00}.json");
            return new[]
            {
                item["current"]!.GetValue<bool>()
                    ? $"Current: {file}" : $"Outdated: {file} ({item["source"]!.GetValue<string>()})",
            }.Concat(item["changes"]!.AsArray().Select(c => $"  {c!.GetValue<string>()}"));
        });
        Assert.Equal(expected, lines);
    }

    [Fact]
    public async Task MigrateInPlaceThenCheckPasses()
    {
        string folder = Folder();
        string current = Path.Combine(folder, "06.json");
        Assert.Equal("independent", JsonNode.Parse(File.ReadAllText(current))!["sampling"]!.GetValue<string>());
        string untouched = File.ReadAllText(current);
        var (code, lines, error) = await Perturb("migrate", folder);
        Assert.True(code == 0, error);
        Assert.Contains($"Current: {current}", lines);
        Assert.Equal(untouched, File.ReadAllText(current));
        foreach (var file in Directory.GetFiles(folder))
            Assert.Equal(Experiment.V3, JsonNode.Parse(File.ReadAllText(file))!["apiVersion"]!.GetValue<string>());
        Assert.Equal(0, (await Perturb("migrate", folder, "--check")).Code);
        Assert.Empty(Directory.GetFiles(folder, ".*"));
    }

    [Fact]
    public async Task AnInvalidDefinitionLeavesEveryFile()
    {
        string folder = Folder();
        var record = Vectors()["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == "a record is never migrated")!;
        File.WriteAllText(Path.Combine(folder, "99.json"), record["input"]!.ToJsonString());
        var before = Snapshot(folder);
        var (code, lines, error) = await Perturb("migrate", folder);
        Assert.Equal(2, code);
        Assert.Empty(lines);
        Assert.Contains($"{Path.Combine(folder, "99.json")}: ", error, StringComparison.Ordinal);
        Assert.Contains(record["error"]!.GetValue<string>(), error, StringComparison.Ordinal);
        Assert.Equal(before, Snapshot(folder));
        string elsewhere = Path.Combine(root, "x");
        var (refused, _, message) = await Perturb("migrate", folder, "--check", "--out", elsewhere);
        Assert.Equal(2, refused);
        Assert.Contains("--check writes nothing", message, StringComparison.Ordinal);
        Assert.False(Path.Exists(elsewhere));
        Assert.Equal(2, (await Perturb("migrate", folder, "--check", "--check")).Code);
        Assert.Equal(2, (await Perturb("migrate", folder, "--check=yes")).Code);
    }
}
