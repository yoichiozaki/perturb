using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

/// <summary>
/// JSON as Python's <c>json.dumps</c> writes it, so that the files and lines of the three command lines are the same
/// bytes (ADR 0046): only ASCII, every other character escaped as <c>\uXXXX</c> in lower case, floats in Python's
/// <c>repr</c>, and Python's separators. The values come from the SDK's own serializer, whose doubles
/// <see cref="FloatConverter"/> has already written as Python floats.
/// </summary>
internal static class PythonJson
{
    internal enum Layout
    {
        /// <summary><c>separators=(",", ":")</c>.</summary>
        Compact,

        /// <summary>The default: <c>", "</c> and <c>": "</c>.</summary>
        Spaced,

        /// <summary><c>indent=2</c>, with <c>"\n"</c> line ends that a writer turns into the platform's.</summary>
        Indented,

        /// <summary><c>indent=2, sort_keys=True</c> for a distilled definition.</summary>
        SortedIndented
    }

    // The members that are floats in Python. The canonical encoding (ADR 0080) writes their integral values as integers,
    // and the lines the command lines print, the only spaced ones, show Python's floats for every contract.
    private static readonly HashSet<string> Rates = new(StringComparer.Ordinal)
        { "failure_rate", "wilson95", "difference", "newcombe95", "mcnemar_p" };

    public static string Write(string json, Layout layout, Func<string, string[]?>? order = null)
    {
        using var document = JsonDocument.Parse(json);
        return Write(document.RootElement, layout, order);
    }

    /// <param name="order">For an object at a path (<c>""</c> for the root, <c>"design"</c> for its member), the order
    /// of its known keys, or null to keep the order they have; unknown keys follow in their order.</param>
    public static string Write(JsonElement value, Layout layout, Func<string, string[]?>? order = null)
    {
        var text = new StringBuilder();
        Append(text, value, layout, 0, "", order);
        return text.ToString();
    }

    private static void Append(StringBuilder text, JsonElement value, Layout layout, int depth, string path,
        Func<string, string[]?>? order)
    {
        switch (value.ValueKind)
        {
            case JsonValueKind.Object:
                {
                    var members = value.EnumerateObject().ToList();
                    if (layout == Layout.SortedIndented)
                        members = [.. members.OrderBy(m => m.Name, StringComparer.Ordinal)];
                    else if (order?.Invoke(path) is { } keys)
                        members = [.. members.OrderBy(m => Array.IndexOf(keys, m.Name) is var i && i < 0 ? keys.Length : i)];
                    Open(text, '{', '}', members.Count, layout, depth, (n, inner) =>
                    {
                        String(text, members[n].Name);
                        text.Append(layout == Layout.Compact ? ":" : ": ");
                        Append(text, members[n].Value, layout, inner, path.Length == 0 ? members[n].Name : $"{path}/{members[n].Name}", order);
                    });
                    break;
                }
            case JsonValueKind.Array:
                {
                    var items = value.EnumerateArray().ToList();
                    Open(text, '[', ']', items.Count, layout, depth, (n, inner) => Append(text, items[n], layout, inner, path, order));
                    break;
                }
            case JsonValueKind.String:
                String(text, value.GetString()!);
                break;
            case JsonValueKind.Number:
                // Python reads a literal with a fraction or an exponent as a float and any other as an int.
                string raw = value.GetRawText();
                text.Append(raw.AsSpan().IndexOfAny('.', 'e', 'E') >= 0
                    || layout == Layout.Spaced && Rates.Contains(path[(path.LastIndexOf('/') + 1)..]) ? Float(value.GetDouble())
                    : raw == "-0" ? "0" : raw);
                break;
            case JsonValueKind.True:
                text.Append("true");
                break;
            case JsonValueKind.False:
                text.Append("false");
                break;
            default:
                text.Append("null");
                break;
        }
    }

    private static void Open(StringBuilder text, char open, char close, int count, Layout layout, int depth,
        Action<int, int> item)
    {
        text.Append(open);
        if (count == 0)
        {
            text.Append(close);
            return;
        }
        for (int n = 0; n < count; n++)
        {
            if (n > 0) text.Append(layout == Layout.Spaced ? ", " : ",");
            if (layout is Layout.Indented or Layout.SortedIndented) text.Append('\n').Append(' ', 2 * (depth + 1));
            item(n, depth + 1);
        }
        if (layout is Layout.Indented or Layout.SortedIndented) text.Append('\n').Append(' ', 2 * depth);
        text.Append(close);
    }

    /// <summary>A JSON string with only printable ASCII, as <c>json.dumps</c> with <c>ensure_ascii</c> writes it.</summary>
    public static void String(StringBuilder text, string value)
    {
        text.Append('"');
        foreach (char c in value)
        {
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
                    if (c is >= ' ' and <= '~') text.Append(c);
                    else text.Append("\\u").Append(((int)c).ToString("x4", CultureInfo.InvariantCulture));
                    break;
            }
        }
        text.Append('"');
    }

    /// <summary>
    /// The shortest digits that read back as <paramref name="x"/>, laid out as Python's <c>repr</c>: a fraction
    /// always, and an exponent of at least two digits below 1e-4 and from 1e16.
    /// </summary>
    /// <exception cref="ArgumentException">The value is not finite, which JSON cannot hold.</exception>
    public static string Float(double x)
    {
        if (!double.IsFinite(x)) throw new ArgumentException("A report holds finite numbers only.", nameof(x));
        if (x == 0) return double.IsNegative(x) ? "-0.0" : "0.0";
        var (sign, digits, power) = Shortest(x);
        if (power is < -4 or >= 16)
            return $"{sign}{digits[0]}{(digits.Length > 1 ? "." + digits[1..] : "")}e{(power < 0 ? '-' : '+')}{Math.Abs(power):00}";
        if (power < 0) return $"{sign}0.{new string('0', -power - 1)}{digits}";
        string head = digits.Length > power + 1 ? digits[..(power + 1)] : digits.PadRight(power + 1, '0');
        string tail = digits.Length > power + 1 ? digits[(power + 1)..] : "0";
        return $"{sign}{head}.{tail}";
    }

    /// <summary>The sign of a finite nonzero number, the shortest digits that read back as it, and the power of ten of the
    /// first digit.</summary>
    internal static (string Sign, string Digits, int Power) Shortest(double x)
    {
        string r = x.ToString("R", CultureInfo.InvariantCulture), sign = "";
        if (r[0] == '-')
        {
            sign = "-";
            r = r[1..];
        }
        int exponent = 0, e = r.IndexOf('E', StringComparison.Ordinal);
        if (e >= 0)
        {
            exponent = int.Parse(r[(e + 1)..], NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture);
            r = r[..e];
        }
        int dot = r.IndexOf('.', StringComparison.Ordinal);
        string whole = dot < 0 ? r : r[..dot], all = whole + (dot < 0 ? "" : r[(dot + 1)..]);
        int leading = all.Length - all.TrimStart('0').Length;
        return (sign, all[leading..].TrimEnd('0'), whole.Length + exponent - leading - 1);
    }

    /// <summary>Writes each double as Python writes a float, so that <see cref="Write(string, Layout, Func{string, string[]?}?)"/>
    /// copies its text.</summary>
    internal sealed class FloatConverter : JsonConverter<double>
    {
        public override double Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options) =>
            reader.GetDouble();

        public override void Write(Utf8JsonWriter writer, double value, JsonSerializerOptions options) =>
            writer.WriteRawValue(Float(value), skipInputValidation: true);
    }
}
