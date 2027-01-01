using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>The base files of conformance/invalid-inputs.json, written once by this command line or of this repository.</summary>
public sealed class InvalidInputBases : IDisposable
{
    public InvalidInputBases() => Files = InvalidInputTests.Bases(Root).GetAwaiter().GetResult();

    public string Root { get; } = Directory.CreateTempSubdirectory("perturb-invalid-bases-").FullName;

    public IReadOnlyDictionary<string, string> Files { get; }

    public void Dispose() => Directory.Delete(Root, recursive: true);
}

/// <summary>
/// The invalid-input matrix of #95: every reader refuses each case of conformance/invalid-inputs.json with exit 2
/// and writes nothing. The commands print to the process's streams, so these tests run alone.
/// </summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class InvalidInputTests(InvalidInputBases bases) : IDisposable, IClassFixture<InvalidInputBases>
{
    private static readonly string[] Textual = ["text", "bytes", "append", "whole"];
    private static readonly JsonSerializerOptions Compact = new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    private readonly string root = Directory.CreateTempSubdirectory("perturb-invalid-").FullName;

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

    private static JsonNode Vectors() => JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "invalid-inputs.json")))!;

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var item in Vectors()["cases"]!.AsArray()) data.Add(item!["name"]!.GetValue<string>());
        return data;
    }

    public static TheoryData<string> Readers()
    {
        var data = new TheoryData<string>();
        foreach (var (name, _) in Vectors()["readers"]!.AsObject()) data.Add(name);
        return data;
    }

    private static async Task<(int Code, string Output, string Error)> Perturb(string[] args)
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

    private static string[] Arguments(JsonArray template, IReadOnlyDictionary<string, string> names) =>
        [.. template.Select(item =>
        {
            var part = item!.GetValue<string>();
            foreach (var (name, value) in names) part = part.Replace("{" + name + "}", value, StringComparison.Ordinal);
            return part.StartsWith("experiments/", StringComparison.Ordinal) ? Repository(part.Split('/')) : part;
        })];

    // Each base file, written by this command line or of this repository.
    internal static async Task<Dictionary<string, string>> Bases(string root)
    {
        var files = new Dictionary<string, string>();
        foreach (var (name, node) in Vectors()["bases"]!.AsObject())
        {
            if (node!["args"] is null)
            {
                files[name] = Repository(node["file"]!.GetValue<string>().Split('/'));
                continue;
            }
            var output = Path.Combine(root, "bases", name);
            var (code, _, error) = await Perturb(Arguments(node["args"]!.AsArray(), new Dictionary<string, string> { ["out"] = output }));
            Assert.True(code == node["exit"]!.GetValue<int>(), $"{name}: exit {code}\n{error}");
            files[name] = Path.Combine(output, node["file"]!.GetValue<string>());
        }
        return files;
    }

    private static (JsonNode Parent, JsonNode? Key) Pointer(JsonNode document, string pointer)
    {
        var parts = pointer.Split('/')[1..];
        foreach (var part in parts[..^1]) document = Step(document, part)!;
        return (document, parts[^1]);
    }

    private static JsonNode? Step(JsonNode node, string part) =>
        node is JsonArray array ? array[int.Parse(part, System.Globalization.CultureInfo.InvariantCulture)] : node[part];

    private static void Put(JsonNode parent, string key, JsonNode? value)
    {
        if (parent is JsonArray array) array[int.Parse(key, System.Globalization.CultureInfo.InvariantCulture)] = value;
        else parent[key] = value;
    }

    private static byte[] Serialize(JsonNode? document) => Encoding.UTF8.GetBytes(document?.ToJsonString(Compact) ?? "null");

    /// <summary>The base with the case's edits, as the vector file describes them.</summary>
    internal static byte[] Edited(byte[] bytes, JsonArray edits)
    {
        var document = JsonNode.Parse(bytes);
        byte[]? data = null;
        foreach (var edit in edits.Select(e => e!.AsObject()))
        {
            if (!Textual.Any(edit.ContainsKey))
            {
                Assert.Null(data);
                var before = Serialize(document);
                if (edit["set"] is { } set)
                {
                    var (parent, key) = Pointer(document!, set.GetValue<string>());
                    Put(parent, key!.GetValue<string>(), edit["value"]?.DeepClone());
                }
                else if (edit["remove"] is { } remove)
                {
                    var (parent, key) = Pointer(document!, remove.GetValue<string>());
                    if (parent is JsonArray array) array.RemoveAt(int.Parse(key!.GetValue<string>(), System.Globalization.CultureInfo.InvariantCulture));
                    else Assert.True(parent.AsObject().Remove(key!.GetValue<string>()), remove.GetValue<string>());
                }
                else if (edit["swap"] is JsonArray swap)
                {
                    var (a, i) = Pointer(document!, swap[0]!.GetValue<string>());
                    var (b, j) = Pointer(document!, swap[1]!.GetValue<string>());
                    var (first, second) = (Step(a, i!.GetValue<string>())?.DeepClone(), Step(b, j!.GetValue<string>())?.DeepClone());
                    Put(a, i.GetValue<string>(), second);
                    Put(b, j.GetValue<string>(), first);
                }
                else if (edit["repeat"] is { } repeat)
                {
                    var (parent, key) = Pointer(document!, repeat.GetValue<string>());
                    var items = Step(parent, key!.GetValue<string>())!.AsArray();
                    var times = edit["times"]!.GetValue<int>();
                    Put(parent, key.GetValue<string>(),
                        new JsonArray([.. Enumerable.Range(0, times).SelectMany(_ => items.Select(item => item?.DeepClone()))]));
                }
                else
                {
                    Assert.Equal("array", edit["wrap"]!.GetValue<string>());
                    document = new JsonArray(document);
                }
                Assert.NotEqual(before, Serialize(document));
                continue;
            }
            data ??= Serialize(document);
            if (edit["append"] is { } append)
            {
                data = [.. data, .. Convert.FromHexString(append.GetValue<string>())];
                continue;
            }
            if (edit["whole"] is { } whole)
            {
                data = Encoding.UTF8.GetBytes(whole.GetValue<string>());
                continue;
            }
            var pair = (edit["text"] ?? edit["bytes"])!.AsArray();
            var (old, replacement) = edit.ContainsKey("text")
                ? (Encoding.UTF8.GetBytes(pair[0]!.GetValue<string>()), Encoding.UTF8.GetBytes(pair[1]!.GetValue<string>()))
                : (Convert.FromHexString(pair[0]!.GetValue<string>()), Convert.FromHexString(pair[1]!.GetValue<string>()));
            var at = data.AsSpan().IndexOf(old);
            Assert.True(at >= 0, edit.ToJsonString());
            data = [.. data[..at], .. replacement, .. data[(at + old.Length)..]];
        }
        return data ?? Serialize(document);
    }

    private async Task<List<(string[] Args, int Code, string Output, string Error, bool Written)>> Read(
        JsonNode item, IReadOnlyDictionary<string, string> files, string folder)
    {
        var baseName = item["base"]!.GetValue<string>();
        var input = Path.Combine(folder, "input.json");
        Directory.CreateDirectory(folder);
        File.WriteAllBytes(input, Edited(File.ReadAllBytes(files[baseName]), item["edits"]!.AsArray()));
        var readers = item["readers"]?.AsArray() ?? Vectors()["readers"]![baseName]!.AsArray();
        var results = new List<(string[], int, string, string, bool)>();
        foreach (var (template, index) in readers.Select((t, i) => (t!.AsArray(), i)))
        {
            var output = Path.Combine(folder, $"out-{index}");
            var names = new Dictionary<string, string>(files) { ["input"] = input, ["out"] = output };
            var args = Arguments(template, names);
            var (code, stdout, stderr) = await Perturb(args);
            results.Add((args, code, stdout, stderr, Path.Exists(output)));
        }
        return results;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task EveryReaderRefusesTheCaseAndWritesNothing(string name)
    {
        var item = Vectors()["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!;
        foreach (var (args, code, output, error, written) in await Read(item, bases.Files, Path.Combine(root, "case")))
        {
            var command = string.Join(' ', args);
            Assert.True(code == 2, $"{command}: exit {code}\n{error}");
            var lines = error.ReplaceLineEndings("\n").TrimEnd('\n').Split('\n');
            Assert.True(lines.Length == 1 && lines[0].StartsWith("perturb: ", StringComparison.Ordinal), $"{command}\n{error}");
            if (item["message"] is { } message) Assert.Equal($"perturb: {message.GetValue<string>()}", lines[0]);
            Assert.True(output.Length == 0, $"{command}\n{output}");
            Assert.False(written, command);
        }
    }

    [Theory]
    [MemberData(nameof(Readers))]
    public async Task EveryReaderTakesTheUneditedBase(string baseName)
    {
        // The negative control: the base, written as the cases write it, is not refused, so a refusal above comes
        // from the case's edit.
        var item = new JsonObject { ["base"] = baseName, ["edits"] = new JsonArray() };
        foreach (var (args, code, _, error, _) in await Read(item, bases.Files, Path.Combine(root, "control")))
            Assert.True(code is 0 or 1 or 3, $"{string.Join(' ', args)}: exit {code}\n{error}");
    }

    [Fact]
    public void TheEditsAreAppliedAsTheVectorsState()
    {
        var text = "{\"a\":[1,2],\"b\":\"x\"}"u8.ToArray();
        string Apply(string edits) => Encoding.UTF8.GetString(Edited(text, JsonNode.Parse(edits)!.AsArray()));
        Assert.Equal("{\"a\":[2,1],\"b\":\"x\"}", Apply("[{\"swap\":[\"/a/0\",\"/a/1\"]}]"));
        Assert.Equal("{\"a\":[2]}", Apply("[{\"remove\":\"/a/0\"},{\"remove\":\"/b\"}]"));
        Assert.Equal("{\"a\":[1,2],\"b\":\"x\",\"c\":null}", Apply("[{\"set\":\"/c\",\"value\":null}]"));
        Assert.Equal("{\"a\":[1,2,1,2],\"b\":\"x\"}", Apply("[{\"repeat\":\"/a\",\"times\":2}]"));
        Assert.Equal("[{\"a\":[1,2],\"b\":\"x\"}]", Apply("[{\"wrap\":\"array\"}]"));
        Assert.Equal("{\"a\":[1,2],\"b\":\"\u00e9\"}", Apply("[{\"text\":[\"\\\"x\\\"\",\"\\\"\u00e9\\\"\"]}]"));
        Assert.Equal([0xEF, 0xBB, 0xBF, .. text], Edited(text, JsonNode.Parse("[{\"bytes\":[\"7b\",\"efbbbf7b\"]}]")!.AsArray()));
        Assert.Equal([.. text, 0x20, 0x78], Edited(text, JsonNode.Parse("[{\"append\":\"2078\"}]")!.AsArray()));
        Assert.Empty(Edited(text, JsonNode.Parse("[{\"whole\":\"\"}]")!.AsArray()));
        Assert.ThrowsAny<Exception>(() => Apply("[{\"set\":\"/b\",\"value\":\"x\"}]"));
        Assert.ThrowsAny<Exception>(() => Apply("[{\"text\":[\"absent\",\"x\"]}]"));
    }
}
