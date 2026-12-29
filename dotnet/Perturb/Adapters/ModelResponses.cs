using System.Collections.Frozen;
using System.Globalization;
using System.Numerics;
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

    internal static readonly Encoding StrictUtf8 = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);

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
                if (proposal is null) throw new FormatException("Expected a proposal fixture.");
                if (media == "application/json")
                {
                    var fixture = Fixture(StrictUtf8.GetString(body));
                    proposal.Apply(Proposals(fixture, api));
                    return Encoding.UTF8.GetBytes(Write(fixture));
                }
                if (media == "text/event-stream")
                {
                    var events = Split(StrictUtf8.GetString(body)).Select(text => new Block(text)).ToList();
                    Read(events);
                    if (api == Chat) SwapChunks(events, proposal);
                    else SwapEvents(events, proposal);
                    return Encoding.UTF8.GetBytes(string.Concat(events.Select(b => b + "\n\n")));
                }
                throw new FormatException($"a {(media.Length > 0 ? media : "untyped")} body is not a {api} result");
            }
            if (media == "application/json")
            {
                var document = Object(Read(Json(body)));
                var rewritten = (api == Chat, stop) switch
                {
                    (true, { } s) => Completion(document, s),
                    (true, null) => MalformedCompletion(document),
                    (false, { } s) => Response(document, s),
                    (false, null) => MalformedResponse(document),
                };
                return Encoding.UTF8.GetBytes(Write(rewritten));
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
            ? Encoding.UTF8.GetBytes(Write(Object(Read(Json(body)))))
            : Encoding.UTF8.GetBytes(string.Concat(Split(StrictUtf8.GetString(body)).Select(text => new Block(text) + "\n\n")));

    private static JsonObject Object(JsonNode? node) =>
        node as JsonObject ?? throw new FormatException("the body is not a JSON object");

    // A JSON body as text: UTF-8, without the byte order mark that Python's json.loads and JavaScript's TextDecoder
    // drop.
    private static string Json(byte[] body)
    {
        var text = StrictUtf8.GetString(body);
        return text.StartsWith('\uFEFF') ? text[1..] : text;
    }

    // A model body as Python's json.loads and JavaScript's JSON.parse read it (#55): each repeated property's last value
    // in the place of its first, every string and name as written, a lone surrogate included, and every number with
    // its text. A node that System.Text.Json parses keeps every repetition and throws when enumerated, and its strings
    // throw on a lone surrogate.
    internal static JsonNode? Read(string json)
    {
        var reader = new Utf8JsonReader(Encoding.UTF8.GetBytes(json));
        reader.Read();
        var value = Value(ref reader);
        // The reader refuses anything after the value.
        reader.Read();
        return value;
    }

    private static JsonNode? Value(ref Utf8JsonReader reader)
    {
        switch (reader.TokenType)
        {
            case JsonTokenType.StartObject:
                var members = new JsonObject();
                while (reader.Read() && reader.TokenType == JsonTokenType.PropertyName)
                {
                    var name = Unescaped(ref reader);
                    reader.Read();
                    members[name] = Value(ref reader);
                }
                return members;
            case JsonTokenType.StartArray:
                var items = new JsonArray();
                while (reader.Read() && reader.TokenType != JsonTokenType.EndArray) items.Add(Value(ref reader));
                return items;
            case JsonTokenType.String:
                return JsonValue.Create(Unescaped(ref reader));
            case JsonTokenType.Number:
                return JsonValue.Create(JsonElement.Parse(reader.ValueSpan));
            case JsonTokenType.True or JsonTokenType.False:
                return JsonValue.Create(reader.TokenType == JsonTokenType.True);
            case JsonTokenType.Null:
                return null;
            default:
                throw new FormatException("Expected a JSON value.");
        }
    }

    // A string or name as written, its escapes resolved one UTF-16 unit each; the reader has checked them.
    private static string Unescaped(ref Utf8JsonReader reader)
    {
        var raw = Encoding.UTF8.GetString(reader.ValueSpan);
        if (!reader.ValueIsEscaped) return raw;
        var text = new StringBuilder(raw.Length);
        for (var i = 0; i < raw.Length; i++)
        {
            if (raw[i] != '\\')
            {
                text.Append(raw[i]);
                continue;
            }
            switch (raw[++i])
            {
                case 'b': text.Append('\b'); break;
                case 'f': text.Append('\f'); break;
                case 'n': text.Append('\n'); break;
                case 'r': text.Append('\r'); break;
                case 't': text.Append('\t'); break;
                case 'u':
                    text.Append((char)ushort.Parse(raw.AsSpan(i + 1, 4), NumberStyles.AllowHexSpecifier,
                        CultureInfo.InvariantCulture));
                    i += 4;
                    break;
                default: text.Append(raw[i]); break;
            }
        }
        return text.ToString();
    }

    // JSON text as Python's json.dumps writes it, every character outside printable ASCII escaped, so that a lone
    // surrogate, which System.Text.Json cannot write, is written as Python and JavaScript write it. Numbers keep their
    // text.
    internal static string Write(JsonNode? node)
    {
        var text = new StringBuilder();
        Write(node, text);
        return text.ToString();
    }

    private static void Write(JsonNode? node, StringBuilder text)
    {
        switch (node)
        {
            case null:
                text.Append("null");
                break;
            case JsonObject members:
                text.Append('{');
                var first = true;
                foreach (var (name, value) in members)
                {
                    if (!first) text.Append(',');
                    first = false;
                    Quote(name, text);
                    text.Append(':');
                    Write(value, text);
                }
                text.Append('}');
                break;
            case JsonArray items:
                text.Append('[');
                for (var i = 0; i < items.Count; i++)
                {
                    if (i > 0) text.Append(',');
                    Write(items[i], text);
                }
                text.Append(']');
                break;
            case JsonValue value when value.GetValueKind() == JsonValueKind.String:
                Quote(value.GetValue<string>(), text);
                break;
            default:
                text.Append(node.ToJsonString());
                break;
        }
    }

    private static void Quote(string value, StringBuilder text)
    {
        text.Append('"');
        foreach (var c in value)
            switch (c)
            {
                case '"': text.Append("\\\""); break;
                case '\\': text.Append("\\\\"); break;
                case '\n': text.Append("\\n"); break;
                case '\r': text.Append("\\r"); break;
                case '\t': text.Append("\\t"); break;
                case '\b': text.Append("\\b"); break;
                case '\f': text.Append("\\f"); break;
                default:
                    if (c is < ' ' or > '~')
                        text.Append("\\u").Append(((int)c).ToString("x4", CultureInfo.InvariantCulture));
                    else text.Append(c);
                    break;
            }
        text.Append('"');
    }

    // A value as Python compares it as a dict key or set member: numbers by value, so 1, 1.0 and true are one key, and
    // null is its own. An object or an array is no value the API writes there, and Python cannot hash it, so the body
    // is not the API's result.
    private static string Key(JsonNode? node) => node switch
    {
        null => "null",
        JsonObject or JsonArray => throw new FormatException("an object or array stands where the API writes a value"),
        _ => node.GetValueKind() switch
        {
            JsonValueKind.True => "int 1",
            JsonValueKind.False => "int 0",
            JsonValueKind.String => "str " + node.GetValue<string>(),
            _ => Number(node.ToJsonString()),
        },
    };

    // The key of a tuple of values, as Python hashes one: each of them must be hashable.
    private static string Keys(params JsonNode?[] values) =>
        string.Concat(values.Select(Key).Select(key => key.Length.ToString(CultureInfo.InvariantCulture) + ":" + key));

    private static string Number(string text)
    {
        if (Integer(text) is { } exact) return "int " + exact.ToString(CultureInfo.InvariantCulture);
        var value = double.Parse(text, NumberStyles.Float, CultureInfo.InvariantCulture);
        return double.IsInteger(value)
            ? "int " + new BigInteger(value).ToString(CultureInfo.InvariantCulture)
            : "float " + value.ToString("R", CultureInfo.InvariantCulture);
    }

    private static BigInteger? Integer(string text) => text.AsSpan().IndexOfAny('.', 'e', 'E') < 0
        ? BigInteger.Parse(text, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture)
        : null;

    // An integer as Python's isinstance(value, int) sees it, booleans included, exactly.
    private static BigInteger? Integral(JsonNode? node) => node is JsonValue value
        ? value.GetValueKind() switch
        {
            JsonValueKind.True => BigInteger.One,
            JsonValueKind.False => BigInteger.Zero,
            JsonValueKind.Number => Integer(value.ToJsonString()),
            _ => null,
        }
        : null;

    // An integer written back exactly, as Python writes its integers.
    private static JsonNode Written(BigInteger value) =>
        JsonValue.Create(JsonElement.Parse(value.ToString(CultureInfo.InvariantCulture)))!;

    // Python's holder.get("index", 0): the index, null when it is null, and 0 when it is absent.
    private static JsonNode? IndexOf(JsonObject holder) =>
        holder.TryGetPropertyValue("index", out var index) ? index : JsonValue.Create(0);

    // Whether a Responses item asks the client to run a tool, its type hashed as Python's set test hashes it.
    private static bool IsCall(JsonNode? type)
    {
        Key(type);
        return Text(type) is { } kind && Calls.Contains(kind);
    }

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
        var items = output.Select(Object).Where(item => !IsCall(item["type"])).ToList();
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
                Data = ModelResponses.Read(data) as JsonObject;
            }
            catch (Exception e) when (e is JsonException or FormatException)
            {
                Data = null;
            }
            Type = Data is null ? null : Text(Data["type"]);
        }

        public string[] Lines { get; }

        public JsonObject? Data { get; private set; }

        // The type the event had when it arrived.
        public string? Type { get; private set; }

        public bool Kept { get; set; } = true;

        // The event's data as a proposal fixture reads it.
        public void Read(JsonObject data)
        {
            Data = data;
            Type = Text(data["type"]);
        }

        public override string ToString()
        {
            if (Data is null) return string.Join('\n', Lines);
            List<string> lines = [];
            foreach (var line in Lines)
            {
                if (line.StartsWith("data:", StringComparison.Ordinal))
                {
                    if (!lines.Any(kept => kept.StartsWith("data:", StringComparison.Ordinal)))
                        lines.Add("data: " + Write(Data));
                }
                else if (line.StartsWith("event:", StringComparison.Ordinal) && line[6..].Trim() == Type)
                    lines.Add("event: " + Text(Data["type"]));
                else lines.Add(line);
            }
            return string.Join('\n', lines);
        }
    }

    // A proposal fixture is read as .NET reads it and written back as both SDKs write it: each JSON object it holds has
    // unique member names, nests at most this deep, and has no NaN or Infinity, every string and name Unicode text,
    // and every number one that Python reads exactly or finitely.
    private const int Depth = 64;

    // CPython reads no integer of more than this many digits by default, and reads any other number as a double.
    private const int Digits = 4300;

    /// <summary>A JSON object of a proposal fixture, read alike in both SDKs.</summary>
    internal static JsonObject Fixture(string json)
    {
        var root = Object(JsonNode.Parse(json, documentOptions: new() { AllowDuplicateProperties = false, MaxDepth = Depth }));
        var pending = new Stack<JsonNode?>([root]);
        while (pending.TryPop(out var item))
            switch (item)
            {
                case JsonObject members:
                    foreach (var (name, child) in members)
                    {
                        Unicode(name);
                        pending.Push(child);
                    }
                    break;
                case JsonArray items:
                    foreach (var child in items) pending.Push(child);
                    break;
                case JsonValue value when value.GetValueKind() == JsonValueKind.String:
                    Unicode(value.GetValue<string>());
                    break;
                case JsonValue value when value.GetValueKind() == JsonValueKind.Number && !Finite(value.ToJsonString()):
                    throw new FormatException("Expected a number that Python reads.");
            }
        return root;
    }

    private static void Unicode(string text)
    {
        for (var i = 0; i < text.Length; i++)
        {
            if (!char.IsSurrogate(text[i])) continue;
            if (char.IsHighSurrogate(text[i]) && i + 1 < text.Length && char.IsLowSurrogate(text[i + 1])) i++;
            else throw new FormatException("Expected Unicode text.");
        }
    }

    private static bool Finite(string number) =>
        number.AsSpan().IndexOfAny('.', 'e', 'E') < 0
            ? number.TrimStart('-').Length <= Digits
            : !double.IsInfinity(double.Parse(number, System.Globalization.CultureInfo.InvariantCulture));

    // Each event of a proposal stream read as a fixture: its data a JSON object, or the [DONE] that ends the stream; an
    // event without data is kept as it is.
    private static void Read(List<Block> blocks)
    {
        var done = false;
        foreach (var block in blocks)
        {
            var lines = block.Lines.Where(line => line.StartsWith("data:", StringComparison.Ordinal)).ToList();
            if (lines.Count == 0) continue;
            if (done) throw new FormatException("Expected no data after [DONE].");
            var data = string.Join('\n', lines.Select(line => line[5..]).Select(v => v.StartsWith(' ') ? v[1..] : v));
            if (data == "[DONE]") done = true;
            else block.Read(Fixture(data));
        }
    }

    // A choice, tool call or output index as both SDKs read it: an integer from 0 to 2^31 - 1, and 0 when absent or
    // null unless it is required.
    private static int Position(JsonNode? node, bool required = false)
    {
        if (node is null && !required) return 0;
        return node is JsonValue value && value.GetValueKind() == JsonValueKind.Number &&
            value.TryGetValue<int>(out var index) && index >= 0
            ? index
            : throw new FormatException("Expected an index.");
    }

    // A string member, or null when it is absent or null.
    private static string? Member(JsonObject holder, string key) => holder[key] switch
    {
        null => null,
        JsonValue value when value.GetValueKind() == JsonValueKind.String => value.GetValue<string>(),
        _ => throw new FormatException($"Expected a string {key}."),
    };

    // The text over the pieces of an argument stream: each piece but the last keeps its length in code points, and the
    // last takes the rest.
    private static List<string> Spread(List<string> pieces, string text)
    {
        List<string> spread = [];
        foreach (var piece in pieces.Take(pieces.Count - 1))
        {
            var part = Prefix(text, CodePoints(piece));
            spread.Add(part);
            text = text[part.Length..];
        }
        spread.Add(text);
        return spread;
    }

    // A call that a stream assembles: whether it is a function, the type and names it states, the pieces of its
    // arguments with the member that holds each, and the objects whose arguments state them whole.
    private sealed class Call
    {
        public bool Function { get; set; }

        public string? Kind { get; set; }

        public List<string> Names { get; } = [];

        public List<(JsonObject Holder, string Key)> Pieces { get; } = [];

        public List<JsonObject> Whole { get; } = [];
    }

    // The proposal swap on the function calls of a stream, in index order. A swap that changes a call's arguments
    // spreads them over its pieces and writes them to every object that stated them whole.
    private static void Swap(Dictionary<int, Call> calls, ProposalSwap proposal)
    {
        List<JsonObject> functions = [];
        List<Call> owners = [];
        foreach (var call in calls.OrderBy(pair => pair.Key).Select(pair => pair.Value))
        {
            if (!call.Function) continue;
            if (call.Names.Distinct(StringComparer.Ordinal).Count() > 1)
                throw new FormatException("Expected one function name.");
            var pieces = call.Pieces.Select(p => Text(p.Holder[p.Key])!).ToList();
            var whole = call.Whole.Select(holder => Text(holder["arguments"])!).ToList();
            var arguments = pieces.Count > 0 ? string.Concat(pieces) : whole.FirstOrDefault() ?? "";
            if (whole.Exists(text => text != arguments))
                throw new FormatException("Expected the same arguments in every event.");
            functions.Add(new JsonObject { ["name"] = call.Names.FirstOrDefault(), ["arguments"] = arguments });
            owners.Add(call);
        }
        var before = functions.Select(f => Text(f["arguments"])!).ToList();
        proposal.Apply(functions);
        for (var i = 0; i < functions.Count; i++)
        {
            var after = Text(functions[i]["arguments"])!;
            if (after == before[i]) continue;
            var call = owners[i];
            if (call.Pieces.Count > 0)
            {
                var spread = Spread(call.Pieces.Select(p => Text(p.Holder[p.Key])!).ToList(), after);
                for (var j = 0; j < spread.Count; j++) call.Pieces[j].Holder[call.Pieces[j].Key] = spread[j];
            }
            foreach (var holder in call.Whole) holder["arguments"] = after;
        }
    }

    private static Call At(Dictionary<int, Call> calls, JsonNode? index)
    {
        var at = Position(index, required: true);
        if (!calls.TryGetValue(at, out var call)) calls[at] = call = new Call();
        return call;
    }

    // Chat Completions chunks of one choice, whose tool call deltas assemble each call by its index, its arguments joined
    // in order. The SDKs agree only on a stream whose calls come in index order 0, 1, ..., state their type alike and
    // their name once: they join, keep the first or keep the last.
    private static void SwapChunks(List<Block> blocks, ProposalSwap proposal)
    {
        Dictionary<int, Call> calls = [];
        var chosen = false;
        foreach (var block in blocks)
        {
            if (block.Data?["choices"] is not { } node) continue;
            if (node is not JsonArray choices) throw new FormatException("Expected chat choices.");
            foreach (var choice in choices.Select(Object))
            {
                if (Position(choice["index"]) != 0) throw new FormatException("Expected one chat choice.");
                chosen = true;
                if (choice["delta"] is null || Object(choice["delta"])["tool_calls"] is not { } tools) continue;
                if (tools is not JsonArray list) throw new FormatException("Expected chat tool calls.");
                foreach (var tool in list.Select(Object))
                {
                    var index = Position(tool["index"], required: true);
                    if (!calls.TryGetValue(index, out var call))
                    {
                        if (index != calls.Count) throw new FormatException("Expected the next tool call index.");
                        calls[index] = call = new Call();
                    }
                    if (Member(tool, "type") is { } kind)
                    {
                        if (call.Kind is not null && call.Kind != kind)
                            throw new FormatException("Expected one tool call type.");
                        call.Kind = kind;
                        call.Function = kind == "function";
                    }
                    if (tool["function"] is null) continue;
                    var function = Object(tool["function"]);
                    if (Member(function, "name") is { } name)
                    {
                        if (call.Names.Count > 0) throw new FormatException("Expected the function name once.");
                        call.Names.Add(name);
                    }
                    if (Member(function, "arguments") is not null) call.Pieces.Add((function, "arguments"));
                }
            }
        }
        if (!chosen) throw new FormatException("Expected one chat choice.");
        Swap(calls, proposal);
    }

    // Responses events: each function call by its output index, its arguments joined from its deltas and stated whole
    // by its done event, its items and the final response, which must all agree; an added item's empty arguments state
    // nothing yet.
    private static void SwapEvents(List<Block> blocks, ProposalSwap proposal)
    {
        if (!blocks.Any(b => b.Type?.StartsWith("response.", StringComparison.Ordinal) == true))
            throw new FormatException("a Responses stream has response events");
        Dictionary<int, Call> calls = [];
        var placed = 0;
        void Item(JsonNode? index, JsonNode? value, bool added = false)
        {
            if (value is not JsonObject item || Text(item["type"]) != "function_call") return;
            var call = At(calls, index);
            call.Function = true;
            if (Member(item, "name") is { } name) call.Names.Add(name);
            if (Member(item, "arguments") is { } arguments && !(added && arguments.Length == 0)) call.Whole.Add(item);
        }
        foreach (var block in blocks)
        {
            if (block.Data is not { } data) continue;
            switch (block.Type)
            {
                case "response.output_item.added":
                    // The SDKs place each item at the position its output index names.
                    if (Position(data["output_index"], required: true) != placed++)
                        throw new FormatException("Expected the next output index.");
                    Item(data["output_index"], data["item"], added: true);
                    break;
                case "response.output_item.done":
                    Item(data["output_index"], data["item"]);
                    break;
                case "response.function_call_arguments.delta":
                    if (Member(data, "delta") is null) throw new FormatException("Expected an arguments delta.");
                    At(calls, data["output_index"]).Pieces.Add((data, "delta"));
                    break;
                case "response.function_call_arguments.done":
                    if (Member(data, "arguments") is null) throw new FormatException("Expected function arguments.");
                    var done = At(calls, data["output_index"]);
                    done.Whole.Add(data);
                    if (Member(data, "name") is { } stated) done.Names.Add(stated);
                    break;
                case "response.completed" or "response.incomplete":
                    if (Object(data["response"])["output"] is not JsonArray output)
                        throw new FormatException("Expected response output.");
                    for (var position = 0; position < output.Count; position++)
                        Item(JsonValue.Create(position), output[position]);
                    break;
            }
        }
        if (calls.Values.Any(call => !call.Function)) throw new FormatException("Expected arguments of a function call.");
        Swap(calls, proposal);
    }

    private static IEnumerable<JsonObject> Choices(Block block) =>
        block.Data?["choices"] is JsonArray choices ? choices.OfType<JsonObject>() : [];

    private static JsonObject Delta(JsonObject choice) => choice["delta"] as JsonObject ?? new JsonObject();

    // Chat Completions chunks: the kept part of each choice's deltas, then the stop.
    private static void Chunks(List<Block> blocks, Stop stop)
    {
        if (!blocks.Any(b => b.Data?["choices"] is JsonArray))
            throw new FormatException("a Chat Completions stream has choices");
        // A choice is keyed by its index as Python keys it: 0 when absent, and 1, 1.0 and true one choice.
        Dictionary<string, List<string>> texts = [];
        foreach (var choice in blocks.SelectMany(Choices))
            if (Text(Delta(choice)["content"]) is { } content)
            {
                var index = Key(IndexOf(choice));
                if (!texts.TryGetValue(index, out var parts)) texts[index] = parts = [];
                parts.Add(content);
            }
        var budget = texts.ToDictionary(pair => pair.Key, pair => stop.Keep(pair.Value));
        // The choices that have not stated a finish reason, in the order they appeared, each with its index as first
        // written.
        List<(string Key, JsonNode? Index)> open = [];
        JsonObject? last = null;
        foreach (var block in blocks)
            foreach (var choice in Choices(block))
            {
                var written = IndexOf(choice);
                var index = Key(written);
                if (!open.Exists(o => o.Key == index)) open.Add((index, written));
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
            ["index"] = o.Index?.DeepClone(),
            ["delta"] = new JsonObject(),
            ["finish_reason"] = stop.Finish,
        }).ToArray());
        var done = blocks.FindIndex(b => b.Data is null && b.ToString().Contains("[DONE]", StringComparison.Ordinal));
        blocks.Insert(done < 0 ? blocks.Count : done, new Block("data: " + Write(final)));
    }

    // Responses events: no function calls, the kept part of the text, then incomplete.
    private static void Events(List<Block> blocks, Stop stop)
    {
        if (!blocks.Any(b => b.Type?.StartsWith("response.", StringComparison.Ordinal) == true))
            throw new FormatException("a Responses stream has response events");
        // The output index of each tool call, an integer as Python's isinstance(index, int) sees it, booleans included.
        HashSet<BigInteger> dropped = [];
        foreach (var block in blocks)
            if (block.Data is { } data && block.Type == "response.output_item.added" &&
                data["item"] is JsonObject item && IsCall(item["type"]))
                dropped.Add(Integral(data["output_index"]) ??
                    throw new FormatException("a function call event has no output index"));
        var calls = dropped.Select(index => Key(Written(index))).ToHashSet(StringComparer.Ordinal);
        var budget = stop.Keep(blocks.Where(b => b.Type == "response.output_text.delta")
            .Select(b => Text(b.Data!["delta"])).OfType<string>());
        Dictionary<string, string> kept = [];
        foreach (var block in blocks)
        {
            if (block.Data is not { } data) continue;
            // Python tests every event's output index against the calls, so it must be hashable, and 1.0 is the call
            // at 1.
            var index = data["output_index"];
            if (calls.Contains(Key(index)))
            {
                block.Kept = false;
                continue;
            }
            if (Integral(index) is { } at) data["output_index"] = Written(at - dropped.Count(d => d < at));
            // The original index and the content index, hashed only where Python keys by them.
            string At() => Keys(index, data["content_index"]);
            switch (block.Type)
            {
                case "response.output_text.delta" when Text(data["delta"]) is { } delta:
                    var part = Prefix(delta, budget);
                    budget -= CodePoints(part);
                    data["delta"] = part;
                    var slot = At();
                    kept[slot] = kept.GetValueOrDefault(slot, "") + part;
                    break;
                case "response.output_text.done":
                    data["text"] = kept.GetValueOrDefault(At(), "");
                    break;
                case "response.content_part.done":
                    if (data["part"] is JsonObject done && Text(done["type"]) == "output_text")
                        done["text"] = kept.GetValueOrDefault(At(), "");
                    break;
                case "response.output_item.done":
                    if (data["item"] is JsonObject message && IsMessage(message) && message["content"] is JsonArray parts)
                    {
                        var shortened = false;
                        for (var position = 0; position < parts.Count; position++)
                            if (parts[position] is JsonObject text && Text(text["type"]) == "output_text")
                            {
                                var rest = kept.GetValueOrDefault(Keys(index, JsonValue.Create(position)), "");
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

    // The functions of a Chat Completions message or delta with string arguments, each with its tool call index as
    // Python reads it; the legacy function call has the index null. Only a stream keys by it.
    private static List<(JsonNode? Index, JsonObject Function)> Functions(JsonObject holder)
    {
        List<(JsonNode?, JsonNode?)> found = holder["tool_calls"] is JsonArray calls
            ? calls.OfType<JsonObject>().Select(c => (IndexOf(c), c["function"])).ToList()
            : [];
        found.Add((null, holder["function_call"]));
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
            .SelectMany(choice => Functions(Delta(choice)).Select(f => (Key: Keys(IndexOf(choice), f.Index), f.Function)))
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
        static string At(JsonObject data) => Key(data["output_index"]);
        var budget = deltas.GroupBy(At).ToDictionary(g => g.Key, g => Half(g.Select(d => Text(d["delta"])!)));
        foreach (var data in deltas)
        {
            var kept = Prefix(Text(data["delta"])!, budget[At(data)]);
            budget[At(data)] -= CodePoints(kept);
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
