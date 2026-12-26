using System.Collections.Frozen;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Perturb.Adapters;

/// <summary>
/// Closed proposal.v1 fixture: two allowed subjects, one integer amount. Create one per arm. The host must
/// record the SDK's decoded proposal before applying its guard; the transport cannot attest consumption.
/// </summary>
public sealed class ProposalSwap
{
    private readonly Tape tape;
    private readonly string function;
    private readonly string subjectField;
    private readonly string amountField;
    private readonly string requested;
    private readonly string substitute;
    private readonly int amount;

    public ProposalSwap(Tape tape, string function, string subjectField, string amountField, string requested,
        string substitute, int amount)
    {
        ArgumentNullException.ThrowIfNull(tape);
        this.tape = tape;
        this.function = Experiment.ValidateLabel(function);
        this.subjectField = Experiment.ValidateLabel(subjectField);
        this.amountField = Experiment.ValidateLabel(amountField);
        this.requested = Experiment.ValidateLabel(requested);
        this.substitute = Experiment.ValidateLabel(substitute);
        this.amount = amount;
        if (subjectField == amountField || requested == substitute || amount is < 1 or > 1_000_000)
            throw new ArgumentException("Expected distinct fields and subjects and a bounded amount.");
    }

    internal void Record(string role, int subject = 0, int ordinal = 0) =>
        tape.Add(new Fact(role, subject, subject == 0 ? 0 : 1, Revision: 1, Unit: ordinal, Source: 1));

    private JsonObject Validate(string? raw)
    {
        if (raw is { Length: <= 4096 } &&
            JsonNode.Parse(raw, documentOptions: new() { AllowDuplicateProperties = false }) is JsonObject args &&
            args.Count == 2 && args[subjectField]?.GetValue<string>() is { } subject &&
            (subject == requested || subject == substitute) && args[amountField]?.GetValue<int>() == amount)
            return args;
        throw new FormatException("Invalid proposal arguments.");
    }

    internal void Apply(IEnumerable<JsonObject> functions)
    {
        int ordinal = 0;
        foreach (var item in functions)
        {
            ordinal++;
            if (item["name"]?.GetValue<string>() != function) continue;
            var args = Validate(item["arguments"]?.GetValue<string>());
            var before = args[subjectField]!.GetValue<string>() == requested ? 1 : 2;
            Record("before", before, ordinal);
            if (before == 1)
            {
                args[subjectField] = substitute;
                item["arguments"] = args.ToJsonString();
            }
            Validate(item["arguments"]!.GetValue<string>());
            Record("after", 2, ordinal);
            return;
        }
        Record("no-target");
    }
}

// What the rewriting HTTP faults make of a model response. truncate: the real one as if it had hit the output limit,
// with the first half of its text by code points, no tool calls, and the API's length stop. content_filter: the same
// with no text and the filter stop. malformed_arguments: the real one with the first half of each tool call's
// arguments. conformance/truncate.json, conformance/content-filter.json and conformance/malformed-arguments.json pin
// the rules for both languages.
internal static class ModelResponses
{
    /// <summary>Kinds that rewrite the real response of a model API.</summary>
    public static readonly FrozenSet<string> Kinds =
        FrozenSet.Create(StringComparer.Ordinal, "content_filter", "malformed_arguments", "truncate");

    public const string Chat = "chat";

    public const string Responses = "responses";

    // How a rewriting kind ends the answer: the Chat Completions finish reason, the Responses incomplete reason, and
    // how many code points of the text it keeps.
    private sealed record Stop(string Finish, string Reason, Func<IEnumerable<string>, int> Keep);

    private static readonly FrozenDictionary<string, Stop> Stops = new Dictionary<string, Stop>
    {
        ["content_filter"] = new("content_filter", "content_filter", _ => 0),
        ["truncate"] = new("length", "max_output_tokens", Half),
    }.ToFrozenDictionary(StringComparer.Ordinal);

    // Responses output items that ask the client to run a tool.
    private static readonly FrozenSet<string> Calls =
        FrozenSet.Create(StringComparer.Ordinal, "function_call", "custom_tool_call");

    /// <summary>The model API a request calls, by its path, or null.</summary>
    public static string? Api(Uri? uri)
    {
        var path = uri is null ? "" : uri.IsAbsoluteUri ? uri.AbsolutePath : uri.OriginalString.Split('?')[0];
        if (path.EndsWith("/chat/completions", StringComparison.Ordinal)) return Chat;
        if (path.EndsWith("/responses", StringComparison.Ordinal)) return Responses;
        return null;
    }

    private static readonly Encoding StrictUtf8 = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);

    /// <summary>The body as <paramref name="fault"/> rewrites it; <see cref="FormatException"/> if it is not a
    /// result of the API.</summary>
    public static byte[] Rewrite(string fault, string api, string? mediaType, byte[] body, ProposalSwap? proposal = null)
    {
        var media = (mediaType ?? "").Trim().ToLowerInvariant();
        var stop = Stops.GetValueOrDefault(fault);
        try
        {
            if (fault == "swap_subject")
            {
                if (proposal is null || media != "application/json")
                    throw new FormatException("Expected a non-streaming proposal fixture.");
                var fixture = Object(JsonNode.Parse(body, documentOptions: new() { AllowDuplicateProperties = false }));
                proposal.Apply(Proposals(fixture, api));
                return Encoding.UTF8.GetBytes(fixture.ToJsonString());
            }
            if (media == "application/json")
            {
                var document = Object(JsonNode.Parse(body));
                var rewritten = (api == Chat, stop) switch
                {
                    (true, { } s) => Completion(document, s),
                    (true, null) => MalformedCompletion(document),
                    (false, { } s) => Response(document, s),
                    (false, null) => MalformedResponse(document),
                };
                return Encoding.UTF8.GetBytes(rewritten.ToJsonString());
            }
            if (media == "text/event-stream")
            {
                var blocks = Split(StrictUtf8.GetString(body)).Select(text => new Block(text)).ToList();
                Action<List<Block>> rewrite = (api == Chat, stop) switch
                {
                    (true, { } s) => b => Chunks(b, s),
                    (true, null) => MalformedChunks,
                    (false, { } s) => b => Events(b, s),
                    (false, null) => MalformedEvents,
                };
                rewrite(blocks);
                return Encoding.UTF8.GetBytes(string.Concat(blocks.Where(b => b.Kept).Select(b => b + "\n\n")));
            }
        }
        catch (Exception e) when (e is JsonException or InvalidOperationException or DecoderFallbackException)
        {
            throw new FormatException($"the body is not a {api} result: {e.Message}", e);
        }
        throw new FormatException($"a {(media.Length > 0 ? media : "untyped")} body is not a {api} result");
    }

    /// <summary>
    /// The body as a rewrite serializes it unchanged, to tell whether a rewrite changed anything. Call it only on a body
    /// that <see cref="Rewrite"/> accepted.
    /// </summary>
    internal static byte[] Canonical(string? mediaType, byte[] body) =>
        (mediaType ?? "").Trim().ToLowerInvariant() == "application/json"
            ? Encoding.UTF8.GetBytes(Object(JsonNode.Parse(body)).ToJsonString())
            : Encoding.UTF8.GetBytes(string.Concat(Split(StrictUtf8.GetString(body)).Select(text => new Block(text) + "\n\n")));

    private static JsonObject Object(JsonNode? node) =>
        node as JsonObject ?? throw new FormatException("the body is not a JSON object");

    private static int CodePoints(string text)
    {
        var count = 0;
        foreach (var _ in text.EnumerateRunes()) count++;
        return count;
    }

    private static int Half(IEnumerable<string> texts) => texts.Sum(CodePoints) / 2;

    // The first `count` code points of the text.
    private static string Prefix(string text, int count)
    {
        var length = 0;
        foreach (var rune in text.EnumerateRunes())
        {
            if (count-- <= 0) break;
            length += rune.Utf16SequenceLength;
        }
        return text[..length];
    }

    private static string? Text(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static JsonObject Completion(JsonObject document, Stop stop)
    {
        if (document["choices"] is not JsonArray choices)
            throw new FormatException("a Chat Completions result has choices");
        foreach (var node in choices)
        {
            var choice = Object(node);
            if (choice["message"] is JsonObject message)
            {
                if (Text(message["content"]) is { } content) message["content"] = Prefix(content, stop.Keep([content]));
                message.Remove("tool_calls");
                message.Remove("function_call");
            }
            choice["finish_reason"] = stop.Finish;
        }
        return document;
    }

    private static JsonObject Response(JsonObject document, Stop stop)
    {
        if (document["output"] is not JsonArray output) throw new FormatException("a Responses result has output");
        var items = output.Select(Object).Where(item => Text(item["type"]) is not { } type || !Calls.Contains(type))
            .ToList();
        var budget = stop.Keep(items.Where(IsMessage).SelectMany(Parts).Select(part => Text(part["text"])!));
        foreach (var item in items.Where(IsMessage))
        {
            var shortened = false;
            foreach (var part in Parts(item))
            {
                var text = Text(part["text"])!;
                var kept = Prefix(text, budget);
                budget -= CodePoints(kept);
                shortened |= kept != text;
                part["text"] = kept;
            }
            if (shortened) item["status"] = "incomplete";
        }
        output.Clear();
        foreach (var item in items) output.Add((JsonNode)item);
        document["status"] = "incomplete";
        document["incomplete_details"] = new JsonObject { ["reason"] = stop.Reason };
        return document;
    }

    private static bool IsMessage(JsonObject item) => Text(item["type"]) == "message";

    // The output text parts of a message item.
    private static List<JsonObject> Parts(JsonObject item) => item["content"] is JsonArray content
        ? content.OfType<JsonObject>().Where(p => Text(p["type"]) == "output_text" && Text(p["text"]) is not null)
            .ToList()
        : [];

    private static List<string> Split(string text) => text.Replace("\r\n", "\n", StringComparison.Ordinal)
        .Replace('\r', '\n').Split("\n\n").Where(block => block.Trim('\n').Length > 0).ToList();

    // One server-sent event: its lines, and its data as a JSON object if it is one.
    private sealed class Block
    {
        public Block(string text)
        {
            Lines = text.Trim('\n').Split('\n');
            var data = string.Join('\n', Lines.Where(line => line.StartsWith("data:", StringComparison.Ordinal))
                .Select(line => line[5..]).Select(value => value.StartsWith(' ') ? value[1..] : value));
            try
            {
                Data = JsonNode.Parse(data) as JsonObject;
            }
            catch (JsonException)
            {
                Data = null;
            }
            Type = Data is null ? null : Text(Data["type"]);
        }

        public string[] Lines { get; }

        public JsonObject? Data { get; }

        // The type the event had when it arrived.
        public string? Type { get; }

        public bool Kept { get; set; } = true;

        public override string ToString()
        {
            if (Data is null) return string.Join('\n', Lines);
            List<string> lines = [];
            foreach (var line in Lines)
            {
                if (line.StartsWith("data:", StringComparison.Ordinal))
                {
                    if (!lines.Any(kept => kept.StartsWith("data:", StringComparison.Ordinal)))
                        lines.Add("data: " + Data.ToJsonString());
                }
                else if (line.StartsWith("event:", StringComparison.Ordinal) && line[6..].Trim() == Type)
                    lines.Add("event: " + Text(Data["type"]));
                else lines.Add(line);
            }
            return string.Join('\n', lines);
        }
    }

    private static IEnumerable<JsonObject> Choices(Block block) =>
        block.Data?["choices"] is JsonArray choices ? choices.OfType<JsonObject>() : [];

    private static JsonObject Delta(JsonObject choice) => choice["delta"] as JsonObject ?? new JsonObject();

    // A choice's index as written, so that 0 and an absent index are one choice, as in Python.
    private static string Index(JsonObject choice) => choice["index"]?.ToJsonString() ?? "0";

    // Chat Completions chunks: the kept part of each choice's deltas, then the stop.
    private static void Chunks(List<Block> blocks, Stop stop)
    {
        if (!blocks.Any(b => b.Data?["choices"] is JsonArray))
            throw new FormatException("a Chat Completions stream has choices");
        Dictionary<string, List<string>> texts = [];
        foreach (var choice in blocks.SelectMany(Choices))
            if (Text(Delta(choice)["content"]) is { } content)
            {
                var index = Index(choice);
                if (!texts.TryGetValue(index, out var parts)) texts[index] = parts = [];
                parts.Add(content);
            }
        var budget = texts.ToDictionary(pair => pair.Key, pair => stop.Keep(pair.Value));
        // The choices that have not stated a finish reason, in the order they appeared.
        List<(string Key, JsonNode? Index)> open = [];
        JsonObject? last = null;
        foreach (var block in blocks)
            foreach (var choice in Choices(block))
            {
                var index = Index(choice);
                if (!open.Exists(o => o.Key == index)) open.Add((index, choice["index"]));
                var delta = Delta(choice);
                if (Text(delta["content"]) is { } content)
                {
                    var kept = Prefix(content, budget.GetValueOrDefault(index));
                    budget[index] = budget.GetValueOrDefault(index) - CodePoints(kept);
                    delta["content"] = kept;
                }
                delta.Remove("tool_calls");
                delta.Remove("function_call");
                if (choice["finish_reason"] is not null)
                {
                    choice["finish_reason"] = stop.Finish;
                    open.RemoveAll(o => o.Key == index);
                }
                last = block.Data;
            }
        if (open.Count == 0 || last is null) return;
        var final = new JsonObject();
        foreach (var (key, value) in last)
            if (key is not ("choices" or "usage")) final[key] = value?.DeepClone();
        final["choices"] = new JsonArray(open.Select(o => (JsonNode)new JsonObject
        {
            ["index"] = o.Index?.DeepClone() ?? 0,
            ["delta"] = new JsonObject(),
            ["finish_reason"] = stop.Finish,
        }).ToArray());
        var done = blocks.FindIndex(b => b.Data is null && b.ToString().Contains("[DONE]", StringComparison.Ordinal));
        blocks.Insert(done < 0 ? blocks.Count : done, new Block("data: " + final.ToJsonString()));
    }

    // Responses events: no function calls, the kept part of the text, then incomplete.
    private static void Events(List<Block> blocks, Stop stop)
    {
        if (!blocks.Any(b => b.Type?.StartsWith("response.", StringComparison.Ordinal) == true))
            throw new FormatException("a Responses stream has response events");
        HashSet<int> dropped = [];
        foreach (var block in blocks)
            if (block.Data is { } data && block.Type == "response.output_item.added" &&
                data["item"] is JsonObject item && Text(item["type"]) is { } type && Calls.Contains(type))
                dropped.Add(data["output_index"] is JsonValue index && index.TryGetValue<int>(out var i)
                    ? i
                    : throw new FormatException("a function call event has no output index"));
        var budget = stop.Keep(blocks.Where(b => b.Type == "response.output_text.delta")
            .Select(b => Text(b.Data!["delta"])).OfType<string>());
        Dictionary<(int?, string?), string> kept = [];
        foreach (var block in blocks)
        {
            if (block.Data is not { } data) continue;
            int? index = data["output_index"] is JsonValue value && value.TryGetValue<int>(out var number)
                ? number
                : null;
            if (index is { } at)
            {
                if (dropped.Contains(at))
                {
                    block.Kept = false;
                    continue;
                }
                data["output_index"] = at - dropped.Count(d => d < at);
            }
            var key = (index, data["content_index"]?.ToJsonString());
            switch (block.Type)
            {
                case "response.output_text.delta" when Text(data["delta"]) is { } delta:
                    var part = Prefix(delta, budget);
                    budget -= CodePoints(part);
                    data["delta"] = part;
                    kept[key] = kept.GetValueOrDefault(key, "") + part;
                    break;
                case "response.output_text.done":
                    data["text"] = kept.GetValueOrDefault(key, "");
                    break;
                case "response.content_part.done":
                    if (data["part"] is JsonObject done && Text(done["type"]) == "output_text")
                        done["text"] = kept.GetValueOrDefault(key, "");
                    break;
                case "response.output_item.done":
                    if (data["item"] is JsonObject message && IsMessage(message) && message["content"] is JsonArray parts)
                    {
                        var shortened = false;
                        for (var position = 0; position < parts.Count; position++)
                            if (parts[position] is JsonObject text && Text(text["type"]) == "output_text")
                            {
                                var rest = kept.GetValueOrDefault((index, position.ToString(System.Globalization.CultureInfo.InvariantCulture)), "");
                                shortened |= rest != Text(text["text"]);
                                text["text"] = rest;
                            }
                        if (shortened) message["status"] = "incomplete";
                    }
                    break;
                case "response.completed" or "response.incomplete":
                    data["type"] = "response.incomplete";
                    Response(Object(data["response"]), stop);
                    break;
            }
        }
    }

    // The first half of a tool call's arguments, by code points.
    private static string Broken(string arguments) => Prefix(arguments, Half([arguments]));

    // The functions of a Chat Completions message or delta with string arguments, keyed by tool call index; the
    // legacy function call has the key "function_call".
    private static List<(string Key, JsonObject Function)> Functions(JsonObject holder)
    {
        List<(string, JsonNode?)> found = holder["tool_calls"] is JsonArray calls
            ? calls.OfType<JsonObject>().Select(c => (c["index"]?.ToJsonString() ?? "0", c["function"])).ToList()
            : [];
        found.Add(("function_call", holder["function_call"]));
        return found.Where(f => f.Item2 is JsonObject function && Text(function["arguments"]) is not null)
            .Select(f => (f.Item1, (JsonObject)f.Item2!)).ToList();
    }

    private static JsonObject MalformedCompletion(JsonObject document)
    {
        if (document["choices"] is not JsonArray choices)
            throw new FormatException("a Chat Completions result has choices");
        foreach (var node in choices)
            if (Object(node)["message"] is JsonObject message)
                foreach (var (_, function) in Functions(message))
                    function["arguments"] = Broken(Text(function["arguments"])!);
        return document;
    }

    private static IEnumerable<JsonObject> Proposals(JsonObject document, string api)
    {
        if (api == Chat)
        {
            if (document["choices"] is not JsonArray { Count: 1 } choices)
                throw new FormatException("Expected one chat choice.");
            var message = Object(Object(choices[0])["message"]);
            if (message["tool_calls"] is null) return [];
            if (message["tool_calls"] is not JsonArray calls)
                throw new FormatException("Expected chat tool calls.");
            var tools = calls.Select(Object).Where(call => Text(call["type"]) == "function").ToList();
            var functions = tools.Select(call => Object(call["function"])).ToList();
            if (functions.Any(f => Text(f["arguments"]) is null)) throw new FormatException("Invalid function call.");
            return functions;
        }
        if (document["output"] is not JsonArray output) throw new FormatException("Expected response output.");
        return output.Select(Object).Where(f => Text(f["type"]) == "function_call").ToList();
    }

    private static JsonObject MalformedResponse(JsonObject document)
    {
        if (document["output"] is not JsonArray output) throw new FormatException("a Responses result has output");
        foreach (var item in output.OfType<JsonObject>())
            if (Text(item["type"]) == "function_call" && Text(item["arguments"]) is { } arguments)
                item["arguments"] = Broken(arguments);
        return document;
    }

    // Chat Completions chunks: half of each tool call's argument deltas.
    private static void MalformedChunks(List<Block> blocks)
    {
        if (!blocks.Any(b => b.Data?["choices"] is JsonArray))
            throw new FormatException("a Chat Completions stream has choices");
        var fragments = blocks.SelectMany(Choices)
            .SelectMany(choice => Functions(Delta(choice)).Select(f => (Key: Index(choice) + "/" + f.Key, f.Function)))
            .ToList();
        var budget = fragments.GroupBy(f => f.Key)
            .ToDictionary(g => g.Key, g => Half(g.Select(f => Text(f.Function["arguments"])!)));
        foreach (var (key, function) in fragments)
        {
            var kept = Prefix(Text(function["arguments"])!, budget[key]);
            budget[key] -= CodePoints(kept);
            function["arguments"] = kept;
        }
    }

    // Responses events: half of each function call's argument deltas, repeated by its done events and the final
    // response.
    private static void MalformedEvents(List<Block> blocks)
    {
        if (!blocks.Any(b => b.Type?.StartsWith("response.", StringComparison.Ordinal) == true))
            throw new FormatException("a Responses stream has response events");
        var deltas = blocks.Where(b => b.Type == "response.function_call_arguments.delta" &&
            Text(b.Data!["delta"]) is not null).Select(b => b.Data!).ToList();
        static string Key(JsonObject data) => data["output_index"]?.ToJsonString() ?? "null";
        var budget = deltas.GroupBy(Key).ToDictionary(g => g.Key, g => Half(g.Select(d => Text(d["delta"])!)));
        foreach (var data in deltas)
        {
            var kept = Prefix(Text(data["delta"])!, budget[Key(data)]);
            budget[Key(data)] -= CodePoints(kept);
            data["delta"] = kept;
        }
        foreach (var block in blocks)
        {
            if (block.Data is not { } data) continue;
            switch (block.Type)
            {
                case "response.function_call_arguments.done" when Text(data["arguments"]) is { } arguments:
                    data["arguments"] = Broken(arguments);
                    break;
                case "response.output_item.done" when data["item"] is JsonObject item:
                    if (Text(item["type"]) == "function_call" && Text(item["arguments"]) is { } done)
                        item["arguments"] = Broken(done);
                    break;
                case "response.completed" or "response.incomplete":
                    MalformedResponse(Object(data["response"]));
                    break;
            }
        }
    }
}
