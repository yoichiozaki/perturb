using System.Globalization;
using System.Text;
using System.Text.Json;

namespace Perturb;

/// <summary>
/// Whether a document derived from records states <see cref="Experiment.V3"/> evidence, which decides only how it is
/// written. It is no part of the document's value, so it equals any other.
/// </summary>
internal readonly struct Provenance(string version) : IEquatable<Provenance>
{
    public bool Canonical { get; } = version == Experiment.V3;

    public bool Equals(Provenance other) => true;

    public override bool Equals(object? obj) => obj is Provenance;

    public override int GetHashCode() => 0;
}

/// <summary>
/// The one encoding of <see cref="Experiment.V3"/> evidence (ADR 0080): compact, only ASCII, fields in schema order after
/// <c>apiVersion</c>, data keys in UTF-16 order, a top-level provenance manifest last, and numbers as ECMAScript writes
/// them. Earlier contracts keep <see cref="PythonJson"/>.
/// </summary>
internal static class CanonicalJson
{
    private const string Statistics = "planned treated suppressed evaluated failed excluded distinct failure_rate wilson95";
    private const string Side = "variant depth budget work control complete halt verdict candidates findings";
    private const string Row = "trial arm outcome issues metrics events facts decisions";
    private const string Change = "finding faults issues before after by";
    private const string Rule = "operation kind agent after invocation chance start end limit ms value domain until calls";

    private const string Definition = "name target hypothesis faults checks facts trials seed max_calls deadline_ms profile " +
        "sampling tolerance confidence domains script";

    // A root is the first of these documents that has the key; a run has none of them.
    private static readonly (string Key, string Fields)[] Roots =
    [
        ("hypothesis", Definition),
        ("persisting", "name target before after verdict new persisting moved masked unsearched fixed unresolved lost " +
            "reasons registered manifest"),
        ("candidates", "name target variant depth budget work control complete halt stoppedAt verdict candidates " +
            "findings varied boundary design registered"),
        ("planned", Statistics),
        ("seeds", "runs seeds verdicts verdict statistics warnings assurance"),
        ("newcombe95", "before after difference newcombe95 verdict method warnings paired registered"),
        ("", "name target variant results design registered verdict assurance")
    ];

    // The field order of the objects under a member; "[]" marks the items of an array. An object that is not here holds
    // data keys.
    private static readonly Dictionary<string, string> Members = new(StringComparer.Ordinal)
    {
        ["design"] = Definition,
        ["faults[]"] = "operation kind agent invocation domain start limit ms value until calls",
        ["checks[]"] = "kind metric limit event prior reset then steps name reference operation role min max per grant " +
            "consume revoke scope closed arm agent",
        ["profile"] = "name case",
        ["script"] = "operation control treatment",
        ["results[]"] = Row,
        ["evidence[]"] = Row,
        ["baseline[]"] = Row,
        ["rows[]"] = Row,
        ["events[]"] = "seq kind name agent rule call stop exposure gather time",
        ["facts[]"] = "role seal subject value revision actor unit source complete anchor call",
        ["decisions[]"] = "passed reason fact reference",
        ["registered"] = "operations kinds added removed",
        ["added"] = "operations kinds",
        ["removed"] = "operations kinds",
        ["assurance"] = "bound confidence evaluated failed required verdict reason",
        ["candidates[]"] = "faults verdict treatments exposures exposed issues evidence",
        ["treatments"] = "passed failed missed",
        ["exposures[]"] = "applied ineffective unknown",
        ["varied[]"] = "after operation agent invocation trials",
        ["boundary"] = "baseline extended calls alone eligible attempted passed violation incomplete ineffective exposed omitted",
        ["extended[]"] = "after rows",
        ["calls[]"] = "after operation agent invocation ordinal capability committed concurrent offers phase",
        ["omitted"] = "incompatible superset varied alone budget stopped size",
        ["before"] = Side + " " + Statistics,
        ["after"] = Side + " " + Statistics,
        ["new[]"] = Change,
        ["persisting[]"] = Change,
        ["masked[]"] = Change,
        ["unsearched[]"] = Change,
        ["fixed[]"] = Change,
        ["unresolved[]"] = Change,
        ["lost[]"] = "faults operation agent invocation trials",
        ["moved[]"] = "finding faults issues before after earlier",
        ["earlier"] = "finding faults",
        ["manifest[]"] = "entry before after",
        ["statistics"] = Statistics,
        ["paired"] = "pairs both before_only after_only neither difference newcombe95 mcnemar_p verdict"
    };

    /// <exception cref="ArgumentException">A number is not finite, which JSON cannot hold.</exception>
    public static string Write(string json)
    {
        var reader = new Utf8JsonReader(Encoding.UTF8.GetBytes(json));
        reader.Read();
        return Value(ref reader, "", "");
    }

    private static string Value(ref Utf8JsonReader reader, string parent, string name)
    {
        switch (reader.TokenType)
        {
            case JsonTokenType.StartObject:
                List<(string Name, string Text)> members = [];
                while (reader.Read() && reader.TokenType != JsonTokenType.EndObject)
                {
                    string key = Text(reader.ValueSpan);
                    reader.Read();
                    members.Add((key, Value(ref reader, name, key)));
                }
                return $"{{{string.Join(',', Ordered(members, parent, name).Select(m => $"{Quoted(m.Name)}:{m.Text}"))}}}";
            case JsonTokenType.StartArray:
                List<string> items = [];
                while (reader.Read() && reader.TokenType != JsonTokenType.EndArray)
                    items.Add(Value(ref reader, parent, name + "[]"));
                return $"[{string.Join(',', items)}]";
            case JsonTokenType.String:
                return Quoted(Text(reader.ValueSpan));
            case JsonTokenType.Number:
                // A literal without a fraction or an exponent is an integer and keeps every digit.
                if (reader.ValueSpan.IndexOfAny(".eE"u8) < 0 && !reader.ValueSpan.SequenceEqual("-0"u8)) goto default;
                return Number(double.Parse(reader.ValueSpan, NumberStyles.Float, CultureInfo.InvariantCulture));
            default:
                return Encoding.UTF8.GetString(reader.ValueSpan);
        }
    }

    private static List<(string Name, string Text)> Ordered(List<(string Name, string Text)> members, string parent, string name)
    {
        members.Sort((a, b) => string.CompareOrdinal(a.Name, b.Name));
        string? shape = name.Length == 0 ? Roots.First(r => r.Key.Length == 0 || members.Any(m => m.Name == r.Key)).Fields
            : name == "faults[]" && (parent is "" or "design") ? Rule
            : Members.GetValueOrDefault(name);
        if (shape is null) return members;
        var fields = shape.Split(' ');
        members = [.. members.OrderBy(m => Array.IndexOf(fields, m.Name) is var i && i < 0 ? fields.Length : i)];
        int version = members.FindIndex(m => m.Name == "apiVersion");
        if (version >= 0) Move(members, version, 0);
        // The changes between two searches list manifest entries in an array, which is no provenance.
        int manifest = name.Length == 0 ? members.FindIndex(m => m.Name == "manifest" && m.Text[0] == '{') : -1;
        if (manifest >= 0) Move(members, manifest, members.Count - 1);
        return members;
    }

    private static void Move(List<(string Name, string Text)> members, int from, int to)
    {
        var member = members[from];
        members.RemoveAt(from);
        members.Insert(to, member);
    }

    private static string Quoted(string value)
    {
        var text = new StringBuilder();
        PythonJson.String(text, value);
        return text.ToString();
    }

    // A token's UTF-16 text. The reader's own GetString refuses an escaped lone surrogate, which every SDK keeps.
    private static string Text(ReadOnlySpan<byte> token)
    {
        string raw = Encoding.UTF8.GetString(token);
        if (!raw.Contains('\\')) return raw;
        var text = new StringBuilder();
        for (int i = 0; i < raw.Length; i++)
        {
            if (raw[i] != '\\')
            {
                text.Append(raw[i]);
                continue;
            }
            char escape = raw[++i];
            if (escape == 'u')
            {
                text.Append((char)ushort.Parse(raw.AsSpan(i + 1, 4), NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture));
                i += 4;
            }
            else
                text.Append(escape switch { 'n' => '\n', 'r' => '\r', 't' => '\t', 'b' => '\b', 'f' => '\f', _ => escape });
        }
        return text.ToString();
    }

    /// <summary>The number as ECMAScript's <c>Number::toString</c> writes it, with zero always <c>0</c>.</summary>
    /// <exception cref="ArgumentException">The value is not finite, which JSON cannot hold.</exception>
    internal static string Number(double x)
    {
        if (!double.IsFinite(x)) throw new ArgumentException("Evidence holds finite numbers only.", nameof(x));
        if (x == 0) return "0";
        var (sign, digits, power) = PythonJson.Shortest(x);
        if (power is < -6 or >= 21)
            return $"{sign}{digits[0]}{(digits.Length > 1 ? "." + digits[1..] : "")}e{(power < 0 ? '-' : '+')}{Math.Abs(power)}";
        if (power < 0) return $"{sign}0.{new string('0', -power - 1)}{digits}";
        return digits.Length <= power + 1 ? sign + digits.PadRight(power + 1, '0')
            : $"{sign}{digits[..(power + 1)]}.{digits[(power + 1)..]}";
    }
}
