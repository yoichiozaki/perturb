using System.Reflection;
using System.Text;
using System.Text.Json;
using Xunit;

namespace Perturb.Tests;

/// <summary>The canonical bytes of perturb.dev/v3alpha1 evidence (ADR 0080, #95).</summary>
public sealed class EncodingTests
{
    private static readonly string Root = FindRoot();
    private static readonly Func<string, string> Encode = typeof(Run).Assembly.GetType("Perturb.CanonicalJson", true)!
        .GetMethod("Write", BindingFlags.Public | BindingFlags.Static)!.CreateDelegate<Func<string, string>>();
    private static readonly Dictionary<string, string> Manifest = new() { ["zone"] = "b", ["Agent"] = "a<\"" };

    private static string FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "encoding.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir.FullName;
    }

    private static JsonDocument Vectors() =>
        JsonDocument.Parse(File.ReadAllBytes(Path.Combine(Root, "conformance", "encoding.json")));

    private static Experiment OversizedUnreachableV1Finding(int size)
    {
        var plan = Experiment.Create("probe", "probe", "test",
            [new Fault("tell", "fail")], [new Check("max", "count", 0)]);
        typeof(Experiment).GetField("<Hypothesis>k__BackingField", BindingFlags.Instance | BindingFlags.NonPublic)!
            .SetValue(plan, new string('x', size));
        return plan;
    }

    [Fact]
    public void OversizedUnreachableV1FindingIsCompactOrRefused()
    {
        var finding = typeof(Reports).GetMethod("Finding", BindingFlags.Static | BindingFlags.NonPublic)!
            .CreateDelegate<Func<Experiment, int, string>>();
        var indented = typeof(Reports).GetMethod("Indented", BindingFlags.Static | BindingFlags.NonPublic)!
            .CreateDelegate<Func<JsonElement, string>>();
        int overhead = Encoding.UTF8.GetByteCount(OversizedUnreachableV1Finding(0).Definition().GetRawText());
        var plan = OversizedUnreachableV1Finding(65536 - overhead - 10);
        string compact = plan.Definition().GetRawText();
        Assert.True(Encoding.UTF8.GetByteCount(compact) <= 65536);
        Assert.True(Encoding.UTF8.GetByteCount(indented(plan.Definition())) > 65536);
        Assert.Equal(Encoding.UTF8.GetBytes(compact), Encoding.UTF8.GetBytes(finding(plan, 1)));
        var tooLarge = OversizedUnreachableV1Finding(65536);
        Assert.True(Encoding.UTF8.GetByteCount(tooLarge.Definition().GetRawText()) > 65536);
        Assert.Contains("even compact", Assert.Throws<ArgumentException>(() => finding(tooLarge, 1)).Message);
    }

    public static TheoryData<string> Cases()
    {
        using var vectors = Vectors();
        return [.. vectors.RootElement.GetProperty("cases").EnumerateArray().Select(c => c.GetProperty("name").GetString()!)];
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public void Shared_values_have_the_canonical_bytes(string name)
    {
        using var vectors = Vectors();
        var vector = vectors.RootElement.GetProperty("cases").EnumerateArray().Single(c => c.GetProperty("name").GetString() == name);
        Assert.Equal(vector.GetProperty("expected").GetString(), Encode(vector.GetProperty("value").GetRawText()));
    }

    [Theory]
    [InlineData("1e999")]
    [InlineData("-1e999")]
    public void A_number_that_is_not_finite_is_refused(string number) =>
        Assert.Throws<ArgumentException>(() => Encode($$"""{"numbers":[{{number}}]}"""));

    [Fact]
    public void An_integer_keeps_every_digit() => Assert.Equal(
        """{"numbers":[9007199254740993,-123456789012345678901234,0,9007199254740992]}""",
        Encode("""{"numbers":[9007199254740993,-123456789012345678901234,-0,9007199254740992.0]}"""));

    [Fact]
    public void Data_keys_keep_their_order_whatever_they_are_named() => Assert.Equal(
        """{"apiVersion":"v","results":[{"metrics":{"Z":1,"apiVersion":2,"manifest":3,"z":4}}],"manifest":{"A":"","apiVersion":"","manifest":"","z":""}}""",
        Encode("""{"manifest":{"z":"","manifest":"","apiVersion":"","A":""},"results":[{"metrics":{"z":4,"manifest":3,"apiVersion":2,"Z":1}}],"apiVersion":"v"}"""));

    [Fact]
    public void The_manifest_changes_of_a_comparison_stay_in_place() => Assert.Equal(
        """{"persisting":[],"registered":{},"manifest":[{"entry":"a","before":null,"after":"1"}],"zeta":1}""",
        Encode("""{"zeta":1,"manifest":[{"before":null,"after":"1","entry":"a"}],"registered":{},"persisting":[]}"""));

    // Every object's members in reverse, so that only the encoder's own tables can restore their order.
    private static void Reverse(Utf8JsonWriter w, JsonElement value)
    {
        if (value.ValueKind == JsonValueKind.Object)
        {
            w.WriteStartObject();
            foreach (var member in value.EnumerateObject().Reverse())
            {
                w.WritePropertyName(member.Name);
                Reverse(w, member.Value);
            }
            w.WriteEndObject();
        }
        else if (value.ValueKind == JsonValueKind.Array)
        {
            w.WriteStartArray();
            foreach (var item in value.EnumerateArray()) Reverse(w, item);
            w.WriteEndArray();
        }
        else value.WriteTo(w);
    }

    private static void Canonical(string json)
    {
        Assert.DoesNotContain(json, c => c is < ' ' or > '~');
        using var document = JsonDocument.Parse(json);
        using var buffer = new MemoryStream();
        using (var w = new Utf8JsonWriter(buffer)) Reverse(w, document.RootElement);
        Assert.Equal(json, Encode(Encoding.UTF8.GetString(buffer.ToArray())));
    }

    private static readonly string[] Definitions = [.. Directory.GetFiles(Path.Combine(Root, "experiments"), "*.json", SearchOption.AllDirectories)
        .Where(path => File.ReadAllText(path).Contains("\"perturb.dev/v3alpha1\"", StringComparison.Ordinal)).Order(StringComparer.Ordinal)];

    private static string Names(JsonElement item) => string.Join(' ', item.EnumerateObject().Select(p => p.Name));

    [Fact]
    public void Every_v3_definition_keeps_its_fields_in_the_order_it_is_written()
    {
        int read = 0;
        foreach (var path in Definitions)
        {
            Experiment design;
            try { design = Experiment.Parse(File.ReadAllText(path)); }
            catch (Exception ex) when (ex is ArgumentException or FormatException or JsonException) { continue; }
            var definition = design.Definition();
            string json = Encode(definition.GetRawText());
            Canonical(json);
            using var written = JsonDocument.Parse(json);
            foreach (var part in new[] { "faults", "checks", "facts" })
                if (definition.TryGetProperty(part, out var items))
                    Assert.Equal(items.EnumerateArray().Select(Names), written.RootElement.GetProperty(part).EnumerateArray().Select(Names));
            ++read;
        }
        Assert.True(read > 10, $"{read}");
    }

    [Fact]
    public async Task Written_v3_files_are_canonical_and_v1_files_are_not_changed()
    {
        string directory = Path.Combine(AppContext.BaseDirectory, $"encoding-{Guid.NewGuid():N}");
        string Read(string folder, string name) => File.ReadAllText(Path.Combine(directory, folder, name));
        try
        {
            var runner = new Runner(ScenarioRegistry.BuiltIns());
            string v1 = File.ReadAllText(Path.Combine(Root, "experiments", "refund.json"));
            var plan = runner.Parse(v1.Replace("perturb.dev/v1\"", "perturb.dev/v3alpha1\"", StringComparison.Ordinal));
            Assert.Equal(Experiment.V3, plan.ApiVersion);
            var broken = await runner.RunAsync(plan, "broken", manifest: Manifest);
            var corrected = await runner.RunAsync(plan, "fixed", manifest: Manifest);
            Reports.Write(corrected, Path.Combine(directory, "run"), broken);
            Reports.WritePool([broken, broken], Path.Combine(directory, "pool"), [corrected, corrected]);
            var before = await runner.ExploreAsync(plan, "broken", 1, 20, manifest: Manifest);
            var after = await runner.ExploreAsync(plan, "fixed", 1, 20);
            Assert.NotEmpty(before.Findings);
            Reports.WriteExploration(before, Path.Combine(directory, "search"));
            var change = Reports.WriteSearchComparison(before, after, Path.Combine(directory, "changes"));
            Assert.NotEmpty(change.Manifest);
            Assert.NotEmpty(change.Fixed);

            foreach (var (folder, name) in new[] { ("run", "run.json"), ("run", "stats.json"), ("run", "comparison.json"),
                ("pool", "pool.json"), ("pool", "comparison.json"), ("search", "explore.json"), ("search", "finding-1.json"),
                ("changes", "changes.json") })
                Canonical(Read(folder, name));
            Assert.Equal(corrected.ToJson(), Read("run", "run.json"));
            Assert.Equal(before.ToJson(), Read("search", "explore.json"));
            Assert.Equal(change.ToJson(), Read("changes", "changes.json"));
            foreach (var json in new[] { corrected.ToJson(), before.ToJson() })
            {
                Assert.StartsWith("{\"apiVersion\":\"perturb.dev/v3alpha1\",\"name\":", json, StringComparison.Ordinal);
                Assert.Contains("\"design\":{\"apiVersion\":\"perturb.dev/v3alpha1\",\"name\":", json, StringComparison.Ordinal);
                Assert.True(json.LastIndexOf(",\"manifest\":{", StringComparison.Ordinal) > json.LastIndexOf("\"registered\":", StringComparison.Ordinal));
            }
            Assert.Contains("\"manifest\":{\"Agent\":\"a<\\\"\",", corrected.ToJson(), StringComparison.Ordinal);
            Assert.Equal(corrected.ToJson(), Run.Parse(Encoding.UTF8.GetBytes(corrected.ToJson())).ToJson());
            Assert.Equal(before.ToJson(), Exploration.Parse(Encoding.UTF8.GetBytes(before.ToJson())).ToJson());
            Assert.Equal(Statistics.Compute(corrected).ToJson(), Read("run", "stats.json"));
            Assert.Equal(Comparison.Compute(broken, corrected).ToJson(), Read("run", "comparison.json"));
            Assert.Equal(Pool.Compute([broken, broken]).ToJson(), Read("pool", "pool.json"));
            Assert.Equal(Comparison.Compute([corrected, corrected], [broken, broken]).ToJson(), Read("pool", "comparison.json"));
            Assert.Contains($"\"comparison\":{Read("run", "comparison.json")}}}", Read("run", "report.html"), StringComparison.Ordinal);
            Assert.Contains("\"failure_rate\":1,", Read("pool", "pool.json"), StringComparison.Ordinal);

            var old = await runner.RunAsync(runner.Parse(v1), "broken", manifest: Manifest);
            Reports.Write(old, Path.Combine(directory, "v1"));
            Assert.Contains("\"deadline_ms\":300000,\"apiVersion\":\"perturb.dev/v1\"}", Read("v1", "run.json"), StringComparison.Ordinal);
            Assert.Contains("\"failure_rate\":1.0,", Statistics.Compute(old).ToJson(), StringComparison.Ordinal);
            Assert.Contains("\"failure_rate\":1.0,", Pool.Compute([old]).ToJson(), StringComparison.Ordinal);
            Assert.Contains("\"failure_rate\":1.0,", Comparison.Compute(old, old).ToJson(), StringComparison.Ordinal);
            Assert.Contains($"{Environment.NewLine}  \"failure_rate\": 1.0,", Read("v1", "stats.json"), StringComparison.Ordinal);
        }
        finally
        {
            if (Directory.Exists(directory)) Directory.Delete(directory, true);
        }
    }
}
