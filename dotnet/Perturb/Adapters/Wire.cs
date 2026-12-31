using System.Globalization;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Perturb.Adapters;

/// <summary>
/// What the wire adapters share (ADR 0051): endpoints, the JSON bodies of requests read and written alike in every
/// SDK, and the probes of a write. <c>McpWireHandler</c>, <c>A2AWireHandler</c> and the model response
/// reader use these helpers and no other adapter's types. It uses only the BCL and the core, and it is internal.
/// </summary>
internal static class Wire
{
    internal const string Unreserved = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~";

    internal const string PathCharacters = Unreserved + "!$&'()*+,;=:@/";

    // An endpoint: the scheme, host, port and normalized path, computed by the same steps in every SDK (ADR 0035), so
    // that they agree on which URLs are one endpoint: an MCP session belongs to its endpoint, and an A2A request names
    // an agent by its endpoint. The host is the ASCII name in lower case, the dotted IPv4 address that Uri reads or the
    // canonical IPv6 address; an IPv6 address with a zone names no endpoint.
    internal static string? Endpoint(Uri uri)
    {
        string host;
        if (uri.HostNameType == UriHostNameType.IPv6)
        {
            if (uri.IdnHost.Contains('%', StringComparison.Ordinal)) return null;
            host = uri.Host;
        }
        else host = uri.IdnHost.ToLowerInvariant();
        return $"{uri.Scheme}://{host}:{uri.Port}{NormalizedPath(uri.AbsolutePath)}";
    }

    // A path normalized as RFC 3986 section 6.2.2 says: an escape of an unreserved character decoded and every other
    // escape in upper case, every other character outside the path's set escaped as UTF-8, and the dot segments
    // removed; then without a trailing slash.
    internal static string NormalizedPath(string path)
    {
        var builder = new StringBuilder(path.Length);
        Span<byte> bytes = stackalloc byte[4];
        for (int i = 0; i < path.Length; i++)
        {
            var c = path[i];
            if (c == '%' && i + 2 < path.Length && char.IsAsciiHexDigit(path[i + 1]) &&
                char.IsAsciiHexDigit(path[i + 2]))
            {
                var decoded = (char)Convert.ToByte(path.Substring(i + 1, 2), 16);
                if (Unreserved.Contains(decoded, StringComparison.Ordinal)) builder.Append(decoded);
                else builder.Append('%').Append(char.ToUpperInvariant(path[i + 1])).Append(char.ToUpperInvariant(path[i + 2]));
                i += 2;
            }
            else if (PathCharacters.Contains(c, StringComparison.Ordinal)) builder.Append(c);
            else
            {
                // A code point as UTF-8, and a lone surrogate as the three bytes that Python's surrogatepass writes.
                int point = c;
                if (char.IsSurrogatePair(path, i)) point = char.ConvertToUtf32(path[i], path[++i]);
                var count = point < 0x80 ? 1 : point < 0x800 ? 2 : point < 0x10000 ? 3 : 4;
                for (int k = count - 1; k > 0; k--, point >>= 6) bytes[k] = (byte)(0x80 | (point & 0x3F));
                bytes[0] = (byte)((count == 1 ? 0 : (0xF00 >> count) & 0xFF) | point);
                foreach (var b in bytes[..count]) builder.Append('%').Append(b.ToString("X2", CultureInfo.InvariantCulture));
            }
        }
        return RemoveDotSegments(builder.ToString()).TrimEnd('/');
    }

    // RFC 3986 section 5.2.4.
    internal static string RemoveDotSegments(string path)
    {
        var input = path;
        var output = new List<string>();
        while (input.Length > 0)
        {
            if (input.StartsWith("../", StringComparison.Ordinal)) input = input[3..];
            else if (input.StartsWith("./", StringComparison.Ordinal)) input = input[2..];
            else if (input.StartsWith("/./", StringComparison.Ordinal)) input = "/" + input[3..];
            else if (input == "/.") input = "/";
            else if (input.StartsWith("/../", StringComparison.Ordinal) || input == "/..")
            {
                input = "/" + input[(input == "/.." ? 3 : 4)..];
                if (output.Count > 0) output.RemoveAt(output.Count - 1);
            }
            else if (input is "." or "..") input = "";
            else
            {
                var end = input.IndexOf('/', input.StartsWith('/') ? 1 : 0);
                output.Add(end == -1 ? input : input[..end]);
                input = end == -1 ? "" : input[end..];
            }
        }
        return string.Concat(output);
    }

    // Whether a write whose request threw changed state, or null when the probe cannot tell.
    internal static async ValueTask<bool?> SettledAsync(Func<CancellationToken, ValueTask<object?>> probe,
        object? before, CancellationToken token)
    {
        try { return !Equals(before, await probe(token).ConfigureAwait(false)); }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
        catch (ExperimentStoppedException) { throw; }
        catch (Exception) { return null; }
    }

    // A request or answer nested deeper than this is not read, in any SDK. A failed A2A task's history holds the
    // message two levels deeper than the request does, so the SDKs parse and write every echo with their defaults.
    internal const int Depth = 64;

    // The JSON body of a POST request, at most Depth deep, or null.
    internal static async Task<JsonElement?> BodyAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        if (request.Method != HttpMethod.Post || request.Content is null) return null;
        var body = await request.Content.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            using var document = JsonDocument.Parse(body, new JsonDocumentOptions { MaxDepth = Depth });
            return document.RootElement.Clone();
        }
        catch (JsonException)
        {
            return null;
        }
    }

    internal static readonly JsonElement EmptyObject = JsonDocument.Parse("{}").RootElement.Clone();

    // The fields that belong to one connection (RFC 9110, section 7.6.1, and the hop-by-hop fields of RFC 2616, section
    // 13.5.1), and the length, which a copy's content states again.
    private static readonly HashSet<string> Hop = new(StringComparer.OrdinalIgnoreCase)
    {
        "Connection", "Content-Length", "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization", "Proxy-Connection",
        "TE", "Trailer", "Transfer-Encoding", "Upgrade",
    };

    // A copy of a request whose body the adapter read, for the completion of a late write (ADR 0064): the same method,
    // URL, version, fields and bytes, without the fields that belong to one connection or that its Connection field
    // names. It is taken while the client's exchange is open; the copy goes when the client stopped waiting long ago and
    // may have disposed its request, so it keeps its own bytes, and each call makes a new message.
    internal static async Task<Func<HttpRequestMessage>> DetachedAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        var body = request.Content is null
            ? null
            : await request.Content.ReadAsByteArrayAsync(cancellationToken).ConfigureAwait(false);
        var named = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        if (request.Headers.NonValidated.TryGetValues("Connection", out var connection))
            foreach (var value in connection)
                foreach (var token in value.Split(','))
                    named.Add(token.Trim());
        static List<(string Name, string[] Values)> Kept(IEnumerable<KeyValuePair<string, HeaderStringValues>> fields,
            HashSet<string> named) =>
            [.. fields.Where(f => !Hop.Contains(f.Key) && !named.Contains(f.Key)).Select(f => (f.Key, f.Value.ToArray()))];
        var fields = Kept(request.Headers.NonValidated, named);
        var content = request.Content is null ? [] : Kept(request.Content.Headers.NonValidated, named);
        var (method, uri, version, policy) = (request.Method, request.RequestUri, request.Version, request.VersionPolicy);
        return () =>
        {
            var copy = new HttpRequestMessage(method, uri) { Version = version, VersionPolicy = policy };
            foreach (var (name, values) in fields) copy.Headers.TryAddWithoutValidation(name, values);
            if (body is not null)
            {
                copy.Content = new ByteArrayContent(body);
                foreach (var (name, values) in content) copy.Content.Headers.TryAddWithoutValidation(name, values);
            }
            return copy;
        };
    }

    internal static string? MethodOf(JsonElement message)
    {
        if (message.ValueKind != JsonValueKind.Object || !Find(message, "method", out var method) ||
            method.ValueKind != JsonValueKind.String)
            return null;
        try
        {
            return method.GetString();
        }
        catch (InvalidOperationException)
        {
            // A method that is not Unicode text names nothing an adapter knows.
            return null;
        }
    }

    // The last value of the object's property of that name, as both SDKs read a repeated property. A name that is not
    // Unicode text, whose reading throws, is no name an adapter looks for; TryGetProperty throws when it meets one.
    internal static bool Find(JsonElement item, string name, out JsonElement value)
    {
        value = default;
        var found = false;
        foreach (var property in item.EnumerateObject())
        {
            string text;
            try
            {
                text = property.Name;
            }
            catch (InvalidOperationException)
            {
                continue;
            }
            if (text != name) continue;
            value = property.Value;
            found = true;
        }
        return found;
    }

    // A JSON value of a request as a node, each repeated property with its last value in its first place, as both
    // SDKs read it. A node parsed from the text would keep every repetition, and throw when enumerated.
    internal static JsonNode? Node(JsonElement value)
    {
        switch (value.ValueKind)
        {
            case JsonValueKind.Object:
                var node = new JsonObject();
                foreach (var property in value.EnumerateObject()) node[property.Name] = Node(property.Value);
                return node;
            case JsonValueKind.Array:
                return new JsonArray([.. value.EnumerateArray().Select(Node)]);
            default:
                return JsonValue.Create(value);
        }
    }

    // The value as a fixture reads it, with each repeated property's last value in its first place, as Python's
    // fixture gets it. The value is at most Depth deep.
    internal static JsonElement Element(JsonElement value)
    {
        using var document = JsonDocument.Parse(Node(value)!.ToJsonString());
        return document.RootElement.Clone();
    }

    // Whether both SDKs can write the JSON back: every string and property name Unicode text, whose reading throws for
    // a lone surrogate, and every number one that Python reads exactly or finitely.
    internal static bool Writable(JsonElement root)
    {
        var pending = new Stack<JsonElement>([root]);
        try
        {
            while (pending.TryPop(out var item))
            {
                if (item.ValueKind == JsonValueKind.String) _ = item.GetString();
                else if (item.ValueKind == JsonValueKind.Number && !Finite(item.GetRawText())) return false;
                else if (item.ValueKind == JsonValueKind.Array)
                    foreach (var child in item.EnumerateArray()) pending.Push(child);
                else if (item.ValueKind == JsonValueKind.Object)
                    foreach (var property in item.EnumerateObject())
                    {
                        _ = property.Name;
                        pending.Push(property.Value);
                    }
            }
        }
        catch (InvalidOperationException)
        {
            return false;
        }
        return true;
    }

    // CPython writes no integer of more than this many digits by default, and reads any other number as a double.
    internal const int Digits = 4300;

    internal static bool Finite(string number) =>
        number.AsSpan().IndexOfAny('.', 'e', 'E') < 0
            ? number.TrimStart('-').Length <= Digits
            : !double.IsInfinity(double.Parse(number, CultureInfo.InvariantCulture));
}
