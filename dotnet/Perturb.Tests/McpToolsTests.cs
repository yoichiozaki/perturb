using System.Text.Json;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Tests;

public sealed class McpToolsTests
{
    private static readonly JsonElement Fixture = Load();

    private static JsonElement Load()
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine(directory.FullName, "conformance", "mcp-tools.json");
            if (File.Exists(path)) return JsonDocument.Parse(File.ReadAllBytes(path)).RootElement.Clone();
        }
        throw new FileNotFoundException("conformance/mcp-tools.json");
    }

    public static TheoryData<int> Accepted() => new(Enumerable.Range(0, Fixture.GetProperty("accepted").GetArrayLength()));
    public static TheoryData<int> Rejected() => new(Enumerable.Range(0, Fixture.GetProperty("rejected").GetArrayLength()));

    private static Dictionary<string, OperationKind> Registered(JsonElement @case) =>
        @case.GetProperty("registered").EnumerateObject().ToDictionary(p => p.Name, p => Kind(p.Value.GetString()!));

    private static OperationKind Kind(string word) =>
        word switch { "read" => OperationKind.Read, "write" => OperationKind.Write, _ => OperationKind.Call };

    private static (string, OperationKind)[] Expected(JsonElement @case) =>
        [.. @case.GetProperty("operations").EnumerateObject().Select(p => (p.Name, Kind(p.Value.GetString()!)))];

    [Theory]
    [MemberData(nameof(Accepted))]
    public void OperationsFollowTheReadOnlyHint(int index)
    {
        var @case = Fixture.GetProperty("accepted")[index];
        var derived = McpTools.Operations(@case.GetProperty("tools"), Registered(@case));
        Assert.Equal(Expected(@case), derived.Select(p => (p.Key, p.Value)));
    }

    [Theory]
    [MemberData(nameof(Rejected))]
    public void ListsThatCannotBeOperationsAreRefused(int index)
    {
        var @case = Fixture.GetProperty("rejected")[index];
        Assert.Throws<FormatException>(() => McpTools.Operations(@case.GetProperty("tools"), Registered(@case)));
    }

    [Fact]
    public void NamesAndHintsGiveTheOperationsOfTheWireForm()
    {
        var @case = Fixture.GetProperty("accepted")[0];
        var tools = @case.GetProperty("tools").GetProperty("tools").EnumerateArray().Select(tool => (
            tool.GetProperty("name").GetString()!,
            tool.TryGetProperty("annotations", out var a) && a.TryGetProperty("readOnlyHint", out var hint)
                ? hint.GetBoolean() : (bool?)null)).ToArray();
        Assert.Equal(Expected(@case), McpTools.Operations(tools, Registered(@case)).Select(p => (p.Key, p.Value)));
        Assert.Throws<FormatException>(() => McpTools.Operations([("lookup", true), ("lookup", null)]));
    }

    [Fact]
    public void SdkPagesGiveTheOperationsOfTheirWireForm()
    {
        // Every page of a paged result as its cursor and its tools' names and hints, as a ListToolsResult states them.
        var @case = Fixture.GetProperty("accepted")[Fixture.GetProperty("accepted").GetArrayLength() - 2];
        static IEnumerable<(string Name, bool? ReadOnlyHint)> Tools(JsonElement page) =>
            [.. page.GetProperty("tools").EnumerateArray().Select(tool => (tool.GetProperty("name").GetString()!,
                tool.TryGetProperty("annotations", out var a) && a.TryGetProperty("readOnlyHint", out var hint)
                    ? hint.GetBoolean() : (bool?)null))];
        var wire = @case.GetProperty("tools").EnumerateArray().ToArray();
        (string?, IEnumerable<(string, bool?)>)[] Pages(Func<JsonElement, string?> cursor) =>
            [.. wire.Select(page => (cursor(page), Tools(page)))];
        var derived = McpTools.Operations(Pages(page =>
            page.TryGetProperty("nextCursor", out var next) ? next.GetString() : null), Registered(@case));
        Assert.Equal(Expected(@case), derived.Select(p => (p.Key, p.Value)));
        Assert.StartsWith("Only the last page",
            Assert.Throws<FormatException>(() => McpTools.Operations(Pages(_ => null))).Message);
        Assert.Contains("one page of several",
            Assert.Throws<FormatException>(() => McpTools.Operations(Pages(_ => "more"))).Message);
    }
}
