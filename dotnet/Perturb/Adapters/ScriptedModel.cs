using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Perturb.Adapters;

/// <summary>
/// What the scripted model has seen when it is asked for its next step: <see cref="Instructions"/> (system and
/// developer text), the user's <see cref="Prompt"/>, each tool result so far as (tool name, text), in order, and the
/// names of the <see cref="Tools"/> it is offered. A result sent as a JSON string is read as the string.
/// </summary>
public sealed record Turn(string Instructions, string Prompt, IReadOnlyList<(string Name, string Text)> Results,
    IReadOnlyList<string> Tools)
{
    /// <summary>How many times the model has called <paramref name="tool"/> and seen its result.</summary>
    public int Called(string tool) => Results.Count(r => r.Name == tool);

    /// <summary>The latest tool result, or null before any.</summary>
    public (string Name, string Text)? Last => Results.Count > 0 ? Results[^1] : null;
}

/// <summary>A tool call the scripted model makes.</summary>
public sealed record ToolCall(string Name, JsonObject? Arguments = null);

/// <summary>
/// The scripted model's next step: a <see cref="ToolCall"/>, several tool calls in one answer, which a framework may
/// run at once (ADR 0067), or a final answer.
/// </summary>
public readonly record struct ScriptStep
{
    private readonly IReadOnlyList<ToolCall>? calls;

    private ScriptStep(IReadOnlyList<ToolCall>? calls, string? answer)
    {
        this.calls = calls;
        Answer = answer;
    }

    /// <summary>The first tool call of the answer, or null for a final answer.</summary>
    public ToolCall? Call => Calls.Count > 0 ? Calls[0] : null;

    /// <summary>The tool calls of the answer, in the model's order; none for a final answer.</summary>
    public IReadOnlyList<ToolCall> Calls => calls ?? [];

    public string? Answer { get; }

    internal bool ProviderError { get; init; }

    public static implicit operator ScriptStep(ToolCall call) =>
        new([call ?? throw new ArgumentNullException(nameof(call))], null);

    public static implicit operator ScriptStep(ToolCall[] calls)
    {
        ArgumentNullException.ThrowIfNull(calls);
        if (calls.Any(c => c is null)) throw new ArgumentException("A step's tool calls are not null.", nameof(calls));
        return new(Array.AsReadOnly((ToolCall[])calls.Clone()), null);
    }

    public static implicit operator ScriptStep(string answer) =>
        new(null, answer ?? throw new ArgumentNullException(nameof(answer)));
}

/// <summary>
/// A scripted model for offline experiments (ADR 0037): it answers Chat Completions and Responses requests as a model
/// would, from a script, a function of what the model has seen so far that returns its next tool call, several tool
/// calls in one answer, or its final answer. A client of the real SDK built on it runs the SDK's own parsing, retries and error handling, so faults on
/// its HTTP traffic reach the agent as a real model's would. Create one per arm: like the service, it keeps the
/// conversations of the responses it returns, so a client may continue with <c>previous_response_id</c>.
/// </summary>
public sealed class ScriptedModel(Func<Turn, ScriptStep> script, string model = "scripted") : HttpMessageHandler
{
    private readonly Func<Turn, ScriptStep> script = script ?? throw new ArgumentNullException(nameof(script));
    private readonly Dictionary<string, JsonArray> stored = [];
    private int requests;
    private bool RecordedOnly { get; init; }
    private int recordedCalls;

    /// <summary>The requests the model has answered or refused.</summary>
    public int Requests => Volatile.Read(ref requests);

    /// <summary>
    /// Answer each request with the next recorded turn for <paramref name="arm"/> (control or treatment).
    /// Provider errors return a retryable HTTP 503. Only <paramref name="arguments"/> supplies tool arguments.
    /// Unlike a conversation script, this model never reads or stores the request body.
    /// </summary>
    public static ScriptedModel Recorded(RecordedScript script, Func<string, JsonObject?> arguments, string arm)
    {
        ArgumentNullException.ThrowIfNull(script);
        ArgumentNullException.ThrowIfNull(arguments);
        var turns = script.ForArm(arm);
        int next = 0;
        return new ScriptedModel(_ =>
        {
            int index = Interlocked.Increment(ref next) - 1;
            // Finish even on overrun: the runner judges divergence from the recorded calls, not an adapter error.
            if (index >= turns.Count) return "Done.";
            var turn = turns[index];
            if (turn.ProviderError) return new ScriptStep { ProviderError = true };
            // An intermediate text turn can settle a conversation without supplying a final reply.
            if (turn.Tools.Count == 0) return index + 1 < turns.Count ? "" : "Done.";
            return turn.Tools.Select(name => new ToolCall(name, arguments(name))).ToArray();
        })
        { RecordedOnly = true };
    }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string path = request.RequestUri?.AbsolutePath ?? "";
        bool chat = path.EndsWith("/chat/completions", StringComparison.Ordinal);
        bool responses = path.EndsWith("/responses", StringComparison.Ordinal);
        if (RecordedOnly && (chat || responses))
        {
            lock (stored)
            {
                int requestNumber = Interlocked.Increment(ref requests);
                var step = script(new Turn("", "", [], []));
                if (step.ProviderError)
                {
                    var error = Json(request, HttpStatusCode.ServiceUnavailable, new JsonObject
                    {
                        ["error"] = new JsonObject
                        {
                            ["message"] = "Recorded provider error",
                            ["type"] = "server_error",
                            ["code"] = "503"
                        }
                    });
                    error.Headers.RetryAfter = new(TimeSpan.Zero);
                    error.Headers.TryAddWithoutValidation("retry-after-ms", "1");
                    return error;
                }
                var answer = chat ? ChatAnswer(step, requestNumber, recordedCalls)
                    : ResponsesAnswer(step, requestNumber, recordedCalls, null);
                recordedCalls += step.Calls.Count;
                return Json(request, HttpStatusCode.OK, answer);
            }
        }
        string text = RecordedOnly || request.Content is null ? "{}"
            : await request.Content.ReadAsStringAsync(cancellationToken).ConfigureAwait(false);
        var body = JsonNode.Parse(text)!.AsObject();
        int number = Interlocked.Increment(ref requests);
        JsonObject document;
        if (chat) document = Completion(body, number);
        else if (responses)
        {
            lock (stored) document = Response(body);
        }
        else
            return Json(request, HttpStatusCode.NotFound,
                new JsonObject { ["error"] = new JsonObject { ["message"] = $"No scripted route for {path}" } });
        return Json(request, HttpStatusCode.OK, document);
    }

    private static HttpResponseMessage Json(HttpRequestMessage request, HttpStatusCode status, JsonObject body) =>
        new(status)
        {
            RequestMessage = request,
            Content = new StringContent(body.ToJsonString(), Encoding.UTF8, "application/json"),
        };

    private static string Text(JsonNode? content) => content switch
    {
        JsonArray parts => string.Concat(parts.OfType<JsonObject>().Select(p => Value(p["text"]))),
        null => "",
        _ => Value(content),
    };

    // Frameworks differ in whether they send a string result as it is or as a JSON string; a script reads the string
    // either way.
    private static string Result(JsonNode? content)
    {
        string text = Text(content);
        if (text.Length < 2 || text[0] != '"' || text[^1] != '"') return text;
        try
        {
            return JsonNode.Parse(text) is JsonValue value && value.GetValueKind() == JsonValueKind.String
                ? value.GetValue<string>() : text;
        }
        catch (JsonException)
        {
            return text;
        }
    }

    private static string Value(JsonNode? node) => node is JsonValue value && value.GetValueKind() == JsonValueKind.String
        ? value.GetValue<string>() : node?.ToJsonString() ?? "";

    private ScriptStep Step(Turn turn)
    {
        var step = script(turn);
        if (step.Calls.Count == 0 && step.Answer is null)
            throw new InvalidOperationException("A script returns a ToolCall, a non-empty list of ToolCalls or a string");
        return step;
    }

    private static string Arguments(ToolCall call) => (call.Arguments ?? []).ToJsonString();

    private JsonObject Completion(JsonObject body, int number)
    {
        var messages = body["messages"]?.AsArray() ?? [];
        var names = messages.OfType<JsonObject>().Where(m => (string?)m["role"] == "assistant")
            .SelectMany(m => m["tool_calls"]?.AsArray().OfType<JsonObject>() ?? [])
            .ToDictionary(c => (string)c["id"]!, c => (string)c["function"]!["name"]!, StringComparer.Ordinal);
        var results = messages.OfType<JsonObject>().Where(m => (string?)m["role"] == "tool")
            .Select(m => (names.GetValueOrDefault((string?)m["tool_call_id"] ?? "") ?? "", Result(m["content"])))
            .ToArray();
        var turn = new Turn(
            string.Concat(messages.OfType<JsonObject>().Where(m => (string?)m["role"] is "system" or "developer")
                .Select(m => Text(m["content"]))),
            messages.OfType<JsonObject>().Where(m => (string?)m["role"] == "user").Select(m => Text(m["content"]))
                .FirstOrDefault() ?? "",
            results,
            [.. (body["tools"]?.AsArray() ?? []).OfType<JsonObject>().Select(t => (string?)t["function"]?["name"] ?? "")]);
        return ChatAnswer(Step(turn), number, results.Length);
    }

    private JsonObject ChatAnswer(ScriptStep step, int number, int offset)
    {
        JsonObject message;
        string finish;
        if (step.Calls.Count > 0)
        {
            message = new JsonObject
            {
                ["role"] = "assistant",
                ["content"] = null,
                ["tool_calls"] = new JsonArray([.. step.Calls.Select((call, n) => (JsonNode)new JsonObject
                {
                    ["id"] = $"call_{offset + 1 + n}",
                    ["type"] = "function",
                    ["function"] = new JsonObject { ["name"] = call.Name, ["arguments"] = Arguments(call) },
                })]),
            };
            finish = "tool_calls";
        }
        else
        {
            message = new JsonObject { ["role"] = "assistant", ["content"] = step.Answer };
            finish = "stop";
        }
        return new JsonObject
        {
            ["id"] = $"chatcmpl-{number}",
            ["object"] = "chat.completion",
            ["created"] = 0,
            ["model"] = model,
            ["choices"] = new JsonArray(new JsonObject
            {
                ["index"] = 0,
                ["finish_reason"] = finish,
                ["message"] = message,
            }),
            ["usage"] = new JsonObject { ["prompt_tokens"] = 50, ["completion_tokens"] = 10, ["total_tokens"] = 60 },
        };
    }

    private JsonObject Response(JsonObject body)
    {
        var items = new JsonArray();
        if ((string?)body["previous_response_id"] is { } previous)
            foreach (var item in stored[previous]) items.Add(item!.DeepClone());
        if (body["input"] is JsonArray input)
            foreach (var item in input) items.Add(item!.DeepClone());
        else
            items.Add((JsonNode)new JsonObject
            {
                ["type"] = "message",
                ["role"] = "user",
                ["content"] = body["input"]?.DeepClone(),
            });
        var objects = items.OfType<JsonObject>().ToArray();
        var names = objects.Where(i => (string?)i["type"] == "function_call")
            .ToDictionary(i => (string)i["call_id"]!, i => (string)i["name"]!, StringComparer.Ordinal);
        var turn = new Turn(
            ((string?)body["instructions"] ?? "") + string.Concat(objects
                .Where(i => (string?)i["role"] is "system" or "developer").Select(i => Text(i["content"]))),
            objects.Where(i => (string?)i["role"] == "user").Select(i => Text(i["content"])).FirstOrDefault() ?? "",
            [.. objects.Where(i => (string?)i["type"] == "function_call_output")
                .Select(i => (names.GetValueOrDefault((string)i["call_id"]!) ?? "", Result(i["output"])))],
            [.. (body["tools"]?.AsArray() ?? []).OfType<JsonObject>().Where(t => (string?)t["type"] == "function")
                .Select(t => (string?)t["name"] ?? "")]);
        var step = Step(turn);
        // A request that forbids tools, such as a framework settling tool results, gets a text answer.
        if (body["tool_choice"] is JsonValue choice && choice.GetValueKind() == JsonValueKind.String
            && choice.GetValue<string>() == "none" && step.Calls.Count > 0)
            step = "";
        return ResponsesAnswer(step, stored.Count + 1, turn.Results.Count, items);
    }

    private JsonObject ResponsesAnswer(ScriptStep step, int number, int offset, JsonArray? items)
    {
        JsonObject[] output = step.Calls.Count > 0
            ? [.. step.Calls.Select((call, n) => new JsonObject
            {
                ["type"] = "function_call",
                ["id"] = n == 0 ? $"fc_{number}" : $"fc_{number}_{n + 1}",
                ["call_id"] = $"call_{offset + 1 + n}",
                ["name"] = call.Name,
                ["arguments"] = Arguments(call),
                ["status"] = "completed",
            })]
            : [new()
            {
                ["type"] = "message",
                ["id"] = $"msg_{number}",
                ["role"] = "assistant",
                ["status"] = "completed",
                ["content"] = new JsonArray(new JsonObject
                {
                    ["type"] = "output_text",
                    ["text"] = step.Answer,
                    ["annotations"] = new JsonArray(),
                }),
            }];
        string response = $"resp_{number}";
        if (items is not null)
        {
            foreach (var item in output) items.Add(item.DeepClone());
            stored[response] = items;
        }
        return new JsonObject
        {
            ["id"] = response,
            ["object"] = "response",
            ["created_at"] = 0,
            ["status"] = "completed",
            ["model"] = model,
            ["output"] = new JsonArray([.. output]),
            ["parallel_tool_calls"] = output.Length > 1,
            ["tool_choice"] = "auto",
            ["tools"] = new JsonArray(),
            ["usage"] = new JsonObject
            {
                ["input_tokens"] = 50,
                ["input_tokens_details"] = new JsonObject { ["cached_tokens"] = 0 },
                ["output_tokens"] = 10,
                ["output_tokens_details"] = new JsonObject { ["reasoning_tokens"] = 0 },
                ["total_tokens"] = 60,
            },
        };
    }
}
