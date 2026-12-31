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
    /// The operations for <paramref name="tools"/>, as JSON a <c>tools/list</c> result, an array of every page of one
    /// in order, or its <c>tools</c> array, after those in <paramref name="registered"/>:
    /// <see cref="OperationKind.Read"/> for a tool annotated <c>readOnlyHint: true</c> and
    /// <see cref="OperationKind.Write"/> for any other. A page is an object with <c>tools</c> and no <c>name</c>; an
    /// array is every page only when each of its items is one. Every page but the last states a <c>nextCursor</c> and
    /// the last states none, so a single result with a <c>nextCursor</c> is one page of several and is refused; pass
    /// every page. A tool's name appears once across the pages. A tool that <paramref name="registered"/> names as a
    /// <see cref="OperationKind.Call"/> stays one, as for a write whose effect the host cannot observe; one that it
    /// names as the other of read and write is refused.
    /// </summary>
    /// <exception cref="FormatException">The list is not a tool list or its pages are not every page in order, a
    /// tool's name is not an operation name or appears twice, a <c>readOnlyHint</c> is not a boolean, or
    /// <paramref name="registered"/> names a tool with the other capability.</exception>
    public static IReadOnlyDictionary<string, OperationKind> Operations(JsonElement tools,
        IReadOnlyDictionary<string, OperationKind>? registered = null)
    {
        List<(bool Cursor, JsonElement Tools)> pages;
        if (Page(tools) is { } single) pages = [single];
        else if (tools.ValueKind == JsonValueKind.Array)
        {
            var each = tools.EnumerateArray().Select(Page).ToList();
            pages = each.Count > 0 && each.All(p => p is not null)
                ? [.. each.Select(p => p!.Value)]
                : [(false, tools)];
        }
        else pages = [(false, tools)];
        List<JsonElement> listed = [];
        for (int n = 1; n <= pages.Count; n++)
        {
            var (cursor, page) = pages[n - 1];
            Paged(cursor, n, pages.Count);
            if (page.ValueKind != JsonValueKind.Array)
                throw new FormatException("Expected a tools/list result or a list of MCP tools.");
            listed.AddRange(page.EnumerateArray());
        }
        List<(string Name, bool? ReadOnlyHint)> parsed = [];
        foreach (var tool in listed)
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

    /// <summary>
    /// The operations for <paramref name="pages"/>, every page of a <c>tools/list</c> result in order, each its
    /// <c>nextCursor</c> and its tools' names and <c>readOnlyHint</c>s, after those in <paramref name="registered"/>.
    /// Every page but the last states a cursor and the last states none. For the pages that an <c>McpClient</c> lists:
    /// <c>McpTools.Operations(pages.Select(p =&gt; (p.NextCursor, p.Tools.Select(t =&gt; (t.Name, t.Annotations?.ReadOnlyHint)))))</c>.
    /// </summary>
    /// <exception cref="FormatException">The pages are not every page in order, a tool's name is not an operation name
    /// or appears twice, or <paramref name="registered"/> names a tool with the other capability.</exception>
    public static IReadOnlyDictionary<string, OperationKind> Operations(
        IEnumerable<(string? NextCursor, IEnumerable<(string Name, bool? ReadOnlyHint)> Tools)> pages,
        IReadOnlyDictionary<string, OperationKind>? registered = null)
    {
        ArgumentNullException.ThrowIfNull(pages);
        var listed = pages.ToList();
        List<(string Name, bool? ReadOnlyHint)> found = [];
        for (int n = 1; n <= listed.Count; n++)
        {
            var (cursor, tools) = listed[n - 1];
            Paged(cursor is not null, n, listed.Count);
            ArgumentNullException.ThrowIfNull(tools, nameof(pages));
            found.AddRange(tools);
        }
        return Operations(found, registered);
    }

    // The nextCursor and tools of a tools/list result, or null for anything else: a result has tools and no name.
    private static (bool Cursor, JsonElement Tools)? Page(JsonElement page)
    {
        if (page.ValueKind != JsonValueKind.Object || !Wire.Find(page, "tools", out var tools) ||
            Wire.Find(page, "name", out _))
            return null;
        return (Wire.Find(page, "nextCursor", out var cursor) && cursor.ValueKind != JsonValueKind.Null, tools);
    }

    // Every page but the last states a cursor, and the last states none.
    private static void Paged(bool cursor, int n, int count)
    {
        if (cursor && n == count)
            throw new FormatException("A tools/list result with nextCursor is one page of several.");
        if (!cursor && n < count)
            throw new FormatException("Only the last page of a tools/list result has no nextCursor.");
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
