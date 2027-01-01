using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// The scripted model's shared vectors (ADR 0037, ADR 0084): each case of conformance/scripted-model.json is one
/// model, which answers its exchanges in order, as in the Python and TypeScript suites.
/// </summary>
public sealed class ScriptedModelTests
{
    private static string Repository(params string[] parts)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine([directory.FullName, .. parts]);
            if (Path.Exists(path)) return path;
        }
        throw new FileNotFoundException(Path.Combine(parts));
    }

    private static readonly JsonArray Cases =
        JsonNode.Parse(File.ReadAllBytes(Repository("conformance", "scripted-model.json")))!["cases"]!.AsArray();

    public static TheoryData<string> Names()
    {
        var data = new TheoryData<string>();
        foreach (var vector in Cases) data.Add((string)vector!["name"]!);
        return data;
    }

    // The answer with each call's arguments parsed: the runtimes may space their JSON differently.
    private static JsonNode? Parsed(JsonNode? node) => node switch
    {
        JsonObject o => new JsonObject(o.Select(p => KeyValuePair.Create(p.Key,
            p.Key == "arguments" && p.Value is JsonValue v && v.GetValueKind() == JsonValueKind.String
                ? JsonNode.Parse(v.GetValue<string>()) : Parsed(p.Value)))),
        JsonArray a => new JsonArray([.. a.Select(Parsed)]),
        _ => node?.DeepClone(),
    };

    [Theory]
    [MemberData(nameof(Names))]
    public async Task TheSharedVectors(string name)
    {
        var exchanges = Cases.Single(c => (string)c!["name"]! == name)!["exchanges"]!.AsArray();
        var steps = exchanges.Select(e => e!["step"]).Where(s => s is not null).ToArray();
        List<Turn> turns = [];
        var model = new ScriptedModel(turn =>
        {
            turns.Add(turn);
            var step = steps[turns.Count - 1]!;
            if (step["answer"] is { } answer) return (string)answer!;
            return step["call"]!.AsArray()
                .Select(c => new ToolCall((string)c!["name"]!, c["arguments"]?.DeepClone().AsObject())).ToArray();
        });
        using var http = new HttpClient(model);
        foreach (var exchange in exchanges)
        {
            int seen = turns.Count;
            var content = new StringContent(exchange!["body"]!.ToJsonString(), Encoding.UTF8, "application/json");
            var request = http.PostAsync("https://scripted.invalid" + (string)exchange["path"]!, content);
            if (exchange["refused"] is not null)
            {
                await Assert.ThrowsAsync<InvalidOperationException>(() => request);
                continue;
            }
            using var response = await request;
            Assert.Equal((int)exchange["status"]!, (int)response.StatusCode);
            var answer = JsonNode.Parse(await response.Content.ReadAsStringAsync());
            Assert.True(JsonNode.DeepEquals(Parsed(exchange["answer"]), Parsed(answer)), answer!.ToJsonString());
            if (exchange["turn"] is not JsonObject expected)
            {
                Assert.Equal(seen, turns.Count);
                continue;
            }
            var turn = Assert.Single(turns.Skip(seen));
            var actual = new JsonObject
            {
                ["instructions"] = turn.Instructions,
                ["prompt"] = turn.Prompt,
                ["results"] = new JsonArray([.. turn.Results.Select(r => (JsonNode)new JsonArray(r.Name, r.Text))]),
                ["tools"] = new JsonArray([.. turn.Tools.Select(t => (JsonNode)t)]),
            };
            Assert.True(JsonNode.DeepEquals(expected, actual), actual.ToJsonString());
        }
        Assert.Equal(exchanges.Count, model.Requests);
    }
}
