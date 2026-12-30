using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// One command-line grammar in the three command lines (#58, ADR 0046), with the shared cases of
/// conformance/arguments.json. The commands print to the process's streams, so these tests run alone.
/// </summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class ArgumentTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory("perturb-arguments-").FullName;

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

    private static JsonNode Vectors() => JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "arguments.json")))!;

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var item in Vectors()["cases"]!.AsArray()) data.Add(item!["name"]!.GetValue<string>());
        return data;
    }

    private static async Task<(int Code, string Output, string Error)> Perturb(params string[] args)
    {
        var (output, error) = (new StringWriter(), new StringWriter());
        var (stdout, stderr) = (Console.Out, Console.Error);
        Console.SetOut(output);
        Console.SetError(error);
        try { return (await Commands.ExecuteAsync(args), output.ToString(), error.ToString()); }
        finally
        {
            Console.SetOut(stdout);
            Console.SetError(stderr);
        }
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task OneGrammarForTheThreeCommandLines(string name)
    {
        var item = Vectors()["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!;
        string refund = Repository("experiments", "refund.json");
        var args = item["args"]!.AsArray().Select(a => a!.GetValue<string>().Replace("{refund}", refund, StringComparison.Ordinal))
            .ToArray();
        var (code, output, error) = await Perturb(args);
        Assert.True(code == item["exit"]!.GetValue<int>(), $"exit {code}\n{output}\n{error}");
        if (item["stdout"] is { } expected)
            Assert.Contains(expected.GetValue<string>().Replace("{version}", Experiment.SdkVersion, StringComparison.Ordinal),
                output, StringComparison.Ordinal);
        if (item["error"] is { } message)
            Assert.Contains($"error: {message.GetValue<string>()}", error, StringComparison.Ordinal);
        if (item["parser"] is { } parser)
            Assert.Equal($"{parser.GetValue<string>()}: error: {item["error"]!.GetValue<string>()}",
                error.TrimEnd('\r', '\n').Split('\n')[^1].TrimEnd('\r'));
    }

    // init writes into the current folder; this collection runs alone, so the test may move the process there.
    private static async Task<(int Code, string Output, string Error)> PerturbIn(string folder, params string[] args)
    {
        string previous = Directory.GetCurrentDirectory();
        Directory.CreateDirectory(folder);
        Directory.SetCurrentDirectory(folder);
        try
        {
            var (code, output, error) = await Perturb(args);
            return (code, output.ReplaceLineEndings("\n"), error.ReplaceLineEndings("\n"));
        }
        finally
        {
            Directory.SetCurrentDirectory(previous);
        }
    }

    [Theory]
    [InlineData("plain")]
    [InlineData("extensions-ai")]
    public async Task InitWritesAToyAgentAndItsHost(string agent)
    {
        string folder = Path.Combine(root, agent);
        var (code, output, error) = await PerturbIn(folder, "init", "--agent", agent);
        Assert.True(code == 0, error);
        Assert.Equal("Created PerturbHost.csproj\nCreated Program.cs\nCreated ToyAgent.cs\n" +
            "Next: dotnet run -- explore\n", output);
        Assert.Contains($"Version=\"[{Experiment.SdkVersion}]\"",
            File.ReadAllText(Path.Combine(folder, "PerturbHost.csproj")), StringComparison.Ordinal);
        Assert.Contains("PerturbHost.RunAsync(args, ToyAgent.Support, \"main\", \"broken\")",
            File.ReadAllText(Path.Combine(folder, "Program.cs")), StringComparison.Ordinal);
        string toy = File.ReadAllText(Path.Combine(folder, "ToyAgent.cs"));
        Assert.Contains($"perturb init --agent {agent}", toy, StringComparison.Ordinal);
        Assert.Contains("harness.Case(\"refund\", \"Please refund order-1.\");", toy, StringComparison.Ordinal);
        // Nothing is overwritten, and nothing is written when one file exists.
        File.Delete(Path.Combine(folder, "ToyAgent.cs"));
        (code, _, error) = await PerturbIn(folder, "init", "--agent", agent);
        Assert.Equal(2, code);
        Assert.Contains("PerturbHost.csproj exists; run init --agent in another folder", error, StringComparison.Ordinal);
        Assert.False(File.Exists(Path.Combine(folder, "ToyAgent.cs")));
    }

    [Fact]
    public async Task InitRefusesAFolderWhoseSourcesTheHostWouldCompile()
    {
        string folder = Path.Combine(root, "repository");
        Directory.CreateDirectory(Path.Combine(folder, "src"));
        File.WriteAllText(Path.Combine(folder, "src", "Agent.cs"), "class Agent;");
        var (code, _, error) = await PerturbIn(folder, "init", "--agent", "plain");
        Assert.Equal(2, code);
        Assert.Contains($"The folder holds {Path.Combine("src", "Agent.cs")}, which the host project would compile",
            error, StringComparison.Ordinal);
        Assert.Equal(["src"], Directory.GetFileSystemEntries(folder).Select(Path.GetFileName));
    }

    [Fact]
    public async Task ValidateReadsTheFilesOfAFolderInCodePointOrder()
    {
        var spec = Vectors()["validate"]!;
        string refund = Repository("experiments", "refund.json");
        foreach (var node in spec["files"]!.AsArray())
        {
            string name = node!.GetValue<string>();
            if (name.EndsWith('/')) Directory.CreateDirectory(Path.Combine(root, name[..^1]));
            else File.Copy(refund, Path.Combine(root, name));
        }
        var (code, output, error) = await Perturb("validate", root);
        Assert.True(code == 0, error);
        Assert.Equal(spec["order"]!.AsArray().Select(n => $"Valid: {Path.Combine(root, n!.GetValue<string>())}"),
            output.Split(Environment.NewLine, StringSplitOptions.RemoveEmptyEntries));
    }

    [Fact]
    public async Task ExploreStopsOnAStopFile()
    {
        string stop = Path.Combine(root, "stop"), found = Path.Combine(root, "found");
        File.WriteAllText(stop, "");
        var (code, output, error) = await Perturb("explore", Repository("experiments", "explore", "refund.json"),
            "--stop-file", stop, "--out", found);
        Assert.True(code == 3, $"{output}\n{error}");
        var document = JsonNode.Parse(File.ReadAllBytes(Path.Combine(found, "explore.json")))!;
        Assert.Equal((false, "incomplete"), (document["complete"]!.GetValue<bool>(), document["verdict"]!.GetValue<string>()));
    }

    [Fact]
    public async Task ExploreRefusesATargetThatIsNotBuiltIn()
    {
        // A team's own agent runs through its host (ADR 0057); the command line runs only the built-in simulations and
        // loads nothing that a definition names.
        var definition = JsonNode.Parse(File.ReadAllBytes(Repository("experiments", "explore", "refund.json")))!;
        definition["target"] = "toy-agent";
        string path = Path.Combine(root, "toy.json"), found = Path.Combine(root, "found");
        File.WriteAllText(path, definition.ToJsonString());
        var (code, _, error) = await Perturb("explore", path, "--out", found);
        Assert.True(code == 2, error);
        Assert.Contains("Target 'toy-agent' is not registered", error, StringComparison.Ordinal);
        Assert.False(Path.Exists(found));
    }

    [Fact]
    public async Task APipeGetsUtf8WhateverTheConsoleEncoding()
    {
        // ADR 0046: the bytes the Python and TypeScript command lines write to a pipe, under a Latin-1 locale on Unix
        // and the OEM code page on Windows alike.
        File.Copy(Repository("experiments", "refund.json"), Path.Combine(root, "\U0001F600.json"));
        var start = new System.Diagnostics.ProcessStartInfo("dotnet")
        {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false
        };
        foreach (var arg in new[] { typeof(Commands).Assembly.Location, "validate", root }) start.ArgumentList.Add(arg);
        start.Environment["LC_ALL"] = "en_US.ISO-8859-1";
        using var process = System.Diagnostics.Process.Start(start)!;
        using var bytes = new MemoryStream();
        var error = process.StandardError.ReadToEndAsync();
        await process.StandardOutput.BaseStream.CopyToAsync(bytes);
        await process.WaitForExitAsync();
        Assert.True(process.ExitCode == 0, await error);
        Assert.Equal($"Valid: {Path.Combine(root, "\U0001F600.json")}{Environment.NewLine}",
            new System.Text.UTF8Encoding(false, true).GetString(bytes.ToArray()));
    }

    [Fact]
    public async Task FilesAndLinesAreTheBytesThePythonSdkWrites()
    {
        // ADR 0046: the Python record's field order, json.dumps's layouts, ElementTree's XML and the platform's line
        // ends, so that the three command lines write and print the same bytes.
        string output = Path.Combine(root, "bytes");
        var (code, printed, error) = await Perturb("run", Repository("experiments", "refund.json"), "--variant", "broken",
            "--out", output);
        Assert.True(code == 1, error);
        Assert.StartsWith("""
            refund-acknowledgement-loss broken Not passed {"planned": 3, "treated": 3, "suppressed": 0, "evaluated": 3, "failed": 3, "excluded": 0, "distinct": 1, "failure_rate": 1.0, "wilson95": null}
            """ + Environment.NewLine, printed, StringComparison.Ordinal);
        string record = File.ReadAllText(Path.Combine(output, "run.json"));
        Assert.StartsWith("""
            {"apiVersion":"perturb.dev/v1","name":"refund-acknowledgement-loss","target":"refund","variant":"broken","results":[{"trial":1,"arm":"control","outcome":"Passed","issues":[],"metrics":{
            """, record, StringComparison.Ordinal);
        Assert.Contains("""
            ,"design":{"name":"refund-acknowledgement-loss","target":"refund","hypothesis":"redacted","faults":[{
            """, record, StringComparison.Ordinal);
        Assert.Contains("""
            "max_calls":64,"deadline_ms":300000,"apiVersion":"perturb.dev/v1"},"verdict":"violation","manifest":{"perturb.sdk":"dotnet",
            """, record, StringComparison.Ordinal);
        string html = File.ReadAllText(Path.Combine(output, "report.html"));
        Assert.Contains($"{{\"before\":null,\"after\":{record},\"comparison\":null}}", html, StringComparison.Ordinal);
        Assert.DoesNotContain('\n', html.Replace(Environment.NewLine, "", StringComparison.Ordinal));
        Assert.StartsWith($"<?xml version='1.0' encoding='utf-8'?>{Environment.NewLine}<testsuite name=\"refund-acknowledgement-loss\" tests=\"6\" failures=\"3\" errors=\"0\"><testcase classname=\"refund\" name=\"1-control\" /><testcase classname=\"refund\" name=\"1-treatment\"><failure message=\"Failed\">",
            File.ReadAllText(Path.Combine(output, "junit.xml")), StringComparison.Ordinal);
        string stats = File.ReadAllText(Path.Combine(output, "stats.json"));
        Assert.StartsWith($"{{{Environment.NewLine}  \"planned\": 3,{Environment.NewLine}", stats, StringComparison.Ordinal);
        Assert.EndsWith($"\"failure_rate\": 1.0,{Environment.NewLine}  \"wilson95\": null{Environment.NewLine}}}", stats,
            StringComparison.Ordinal);
    }

    [Fact]
    public void RecordsEscapeAndReadNumbersAsJsonDumps()
    {
        // Text outside printable ASCII is escaped in lower case, per UTF-16 unit; a number with a fraction or an
        // exponent is a float and any other an int, as Python reads and writes them (ADR 0046).
        using var design = System.Text.Json.JsonDocument.Parse(
            """{"trials":1,"apiVersion":"perturb.dev/v1","seed":0.5e1,"max_calls":-0,"name":"n","x":123456789012345678901,"y":2.50}""");
        var run = new Run("perturb.dev/v1", "\u00e9\u2028\U0001F600\u007f\"\\\n\r\t\b\f<&'+", "t", "fixed", [],
            design.RootElement.Clone());
        Assert.StartsWith("""
            {"apiVersion":"perturb.dev/v1","name":"\u00e9\u2028\ud83d\ude00\u007f\"\\\n\r\t\b\f<&'+","target":"t","variant":"fixed","results":[],"design":{"name":"n","trials":1,"seed":5.0,"max_calls":0,"apiVersion":"perturb.dev/v1","x":123456789012345678901,"y":2.5},
            """, run.ToJson(), StringComparison.Ordinal);
    }
}
