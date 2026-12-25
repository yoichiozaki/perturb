using System.Text.Json;

namespace Perturb.Adapters;

/// <summary>
/// Operations for the tools of a Model Context Protocol server. A server states in each tool's annotations whether the
/// tool changes its environment: <c>readOnlyHint: true</c> says that it does not, and the protocol assumes that a tool
/// without that hint may. <see cref="McpTools"/> turns a server's tool list into the operations a scenario registers, so
/// a host does not restate them, and an exploration offers <c>response_loss</c> on every tool that the server does not
/// mark read-only. A write still needs a commit probe in the tool adapter that runs it. It is the C# counterpart of
/// Python's <c>perturb.adapters.mcp.operations</c> and needs no MCP package.
/// </summary>
public static class McpTools
{
    /// <summary>
    /// The operations for <paramref name="tools"/>, a <c>tools/list</c> result or its <c>tools</c> array as JSON, after
    /// those in <paramref name="registered"/>: <see cref="OperationKind.Read"/> for a tool annotated
    /// <c>readOnlyHint: true</c> and <see cref="OperationKind.Write"/> for any other. A result with a
    /// <c>nextCursor</c> is one page of several and is refused; pass every page's tools. A tool that
    /// <paramref name="registered"/> names as a <see cref="OperationKind.Call"/> stays one, as for a write whose effect
    /// the host cannot observe; one that it names as the other of read and write is refused.
    /// </summary>
    /// <exception cref="FormatException">The list is not a tool list, a tool's name is not an operation name or appears
    /// twice, a <c>readOnlyHint</c> is not a boolean, or <paramref name="registered"/> names a tool with the other
    /// capability.</exception>
    public static IReadOnlyDictionary<string, OperationKind> Operations(JsonElement tools,
        IReadOnlyDictionary<string, OperationKind>? registered = null)
    {
        var list = tools;
        if (tools.ValueKind == JsonValueKind.Object)
        {
            if (tools.TryGetProperty("nextCursor", out var cursor) && cursor.ValueKind != JsonValueKind.Null)
                throw new FormatException("A tools/list result with nextCursor is one page of several.");
            if (!tools.TryGetProperty("tools", out list))
                throw new FormatException("Expected a tools/list result or a list of MCP tools.");
        }
        if (list.ValueKind != JsonValueKind.Array)
            throw new FormatException("Expected a tools/list result or a list of MCP tools.");
        List<(string Name, bool? ReadOnlyHint)> parsed = [];
        foreach (var tool in list.EnumerateArray())
        {
            int n = parsed.Count + 1;
            if (tool.ValueKind != JsonValueKind.Object) throw new FormatException($"MCP tool {n} is not an object.");
            var name = Name(tool.TryGetProperty("name", out var value) && value.ValueKind == JsonValueKind.String
                ? value.GetString() : null, n);
            bool? hint = null;
            if (tool.TryGetProperty("annotations", out var annotations) && annotations.ValueKind != JsonValueKind.Null)
            {
                if (annotations.ValueKind != JsonValueKind.Object)
                    throw new FormatException($"MCP tool {n} has annotations that are not an object.");
                if (annotations.TryGetProperty("readOnlyHint", out var readOnly) && readOnly.ValueKind != JsonValueKind.Null)
                    hint = readOnly.ValueKind switch
                    {
                        JsonValueKind.True => true,
                        JsonValueKind.False => false,
                        _ => throw new FormatException($"MCP tool '{name}' has a readOnlyHint that is not a boolean.")
                    };
            }
            parsed.Add((name, hint));
        }
        return Operations(parsed, registered);
    }

    /// <summary>
    /// The operations for <paramref name="tools"/>, each a name and its <c>readOnlyHint</c>, after those in
    /// <paramref name="registered"/>. For the tools of an <c>McpClient</c>:
    /// <c>McpTools.Operations(tools.Select(t =&gt; (t.Name, t.ProtocolTool.Annotations?.ReadOnlyHint)))</c>.
    /// </summary>
    /// <exception cref="FormatException">A tool's name is not an operation name or appears twice, or
    /// <paramref name="registered"/> names a tool with the other capability.</exception>
    public static IReadOnlyDictionary<string, OperationKind> Operations(IEnumerable<(string Name, bool? ReadOnlyHint)> tools,
        IReadOnlyDictionary<string, OperationKind>? registered = null)
    {
        ArgumentNullException.ThrowIfNull(tools);
        Dictionary<string, OperationKind> found = new(StringComparer.Ordinal);
        foreach (var (name, hint) in tools)
        {
            Name(name, found.Count + 1);
            if (!found.TryAdd(name, hint == true ? OperationKind.Read : OperationKind.Write))
                throw new FormatException($"MCP tool '{name}' is listed twice.");
        }
        Dictionary<string, OperationKind> merged = new(StringComparer.Ordinal);
        foreach (var (name, kind) in registered ?? new Dictionary<string, OperationKind>()) merged[name] = kind;
        foreach (var (name, kind) in found)
        {
            if (merged.TryGetValue(name, out var known))
            {
                if (known == OperationKind.Call) continue;
                if (known != kind)
                    throw new FormatException($"'{name}' is registered as a {Word(known)}, but the server annotates it as a {Word(kind)}.");
            }
            merged[name] = kind;
        }
        return merged.AsReadOnly();
    }

    private static string Name(string? name, int n)
    {
        try
        {
            return Experiment.ValidateLabel(name ?? "");
        }
        catch (FormatException)
        {
            throw new FormatException($"MCP tool {n} needs a name that is an operation name: a letter, then up to 63 " +
                "letters, digits, '_', '.' or '-'.");
        }
    }

    private static string Word(OperationKind kind) =>
        kind switch { OperationKind.Read => "read", OperationKind.Write => "write", _ => "call" };
}
