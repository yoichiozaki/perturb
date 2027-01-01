using System.Text.Json;

namespace Perturb;

/// <summary>
/// <c>perturb migrate</c> (ADR 0083): a definition of an earlier contract in the current one, with each change that can
/// alter its verdict. Records are never migrated: they keep the contract they were made in (ADR 0020).
/// </summary>
internal static class Migration
{
    /// <summary>The contract <c>perturb migrate</c> writes.</summary>
    internal const string Target = Experiment.V3;

    internal const string Sampling = "sampling: now required; set to scripted, so compare judges a change by the "
        + "exact method and warns of attrition, and pool refuses --bound";

    internal const string Crashes = "crashes: a treatment that ends on an unhandled fault after every rule applied "
        + "counts as failed in statistics, comparisons and pools";

    /// <summary>One definition in <see cref="Target"/>: the apiVersion it was read in, the migrated design and each
    /// change that can alter its verdict.</summary>
    internal sealed record Result(string Source, Experiment Plan, IReadOnlyList<string> Changes)
    {
        /// <summary>Whether the definition was already in <see cref="Target"/> as written.</summary>
        public bool Current => Source == Target && Changes.Count == 0;

        /// <summary>
        /// The migrated definition as <c>run</c> reads it: indented when the file, with the platform's line ends, holds
        /// at most 64 KiB, else compact.
        /// </summary>
        public string Text()
        {
            var definition = Plan.Definition();
            string indented = Reports.Indented(definition);
            if (System.Text.Encoding.UTF8.GetByteCount(indented) <= Experiment.ByteLimit) return indented;
            using var buffer = new MemoryStream();
            using (var writer = new Utf8JsonWriter(buffer, Exploration.FileOptions with { Indented = false }))
                definition.WriteTo(writer);
            string compact = System.Text.Encoding.UTF8.GetString(buffer.ToArray());
            int bytes = System.Text.Encoding.UTF8.GetByteCount(compact);
            if (bytes > Experiment.ByteLimit)
                throw new FormatException(
                    $"The migrated definition takes {bytes} bytes even compact, and run reads at most 65,536.");
            return compact;
        }
    }

    /// <summary>
    /// Read a definition of <c>perturb.dev/v1alpha1</c>, <c>v1</c>, the preview <c>v3alpha1</c> or <c>v3</c>, or a
    /// <c>perturb.dev/v2</c> plan, which becomes a profile definition, and write it in <see cref="Target"/>. A record
    /// is refused.
    /// </summary>
    internal static Result Migrate(ReadOnlyMemory<byte> data)
    {
        if (data.Length > Experiment.ByteLimit) throw new FormatException("Definition exceeds 64 KiB.");
        using var document = JsonDocument.Parse(data, new() { MaxDepth = 16, AllowDuplicateProperties = false });
        var root = document.RootElement;
        if (root.ValueKind != JsonValueKind.Object) throw new FormatException("Expected a JSON object.");
        if (root.TryGetProperty("design", out _))
            throw new FormatException("This is a record, not a definition: a record keeps the contract it was made in "
                + "and is never migrated.");
        string? version = root.TryGetProperty("apiVersion", out var named) && named.ValueKind == JsonValueKind.String
            ? named.GetString() : null;
        if (version == Semantic.Version) return Plan(root, data);
        if (version is not (Experiment.LegacyVersion or Experiment.Version or Experiment.Preview or Experiment.V3))
            throw new FormatException($"Migrate a definition of {Experiment.LegacyVersion}, {Experiment.Version}, "
                + $"{Experiment.Preview} or {Experiment.V3}, or a {Semantic.Version} plan.");
        var custom = new HashSet<string>(StringComparer.Ordinal);
        if (root.TryGetProperty("faults", out var faults) && faults.ValueKind == JsonValueKind.Array)
            foreach (var fault in faults.EnumerateArray())
                if (fault.ValueKind == JsonValueKind.Object && fault.TryGetProperty("kind", out var kind)
                    && kind.ValueKind == JsonValueKind.String && !Experiment.IsBuiltIn(kind.GetString()!))
                    custom.Add(kind.GetString()!);
        var changes = new List<string>();
        if (!root.TryGetProperty("sampling", out _)) changes.Add(Sampling);
        if (version is Experiment.Preview or Experiment.V3)
            return new(version, Experiment.ParseElement(Renamed(root, changes.Count != 0), custom), changes.AsReadOnly());
        var plan = Experiment.Parse(data, custom);
        changes.AddRange(Earlier(plan));
        return new(version, plan.Migrated(custom), changes.AsReadOnly());
    }

    // The preview has the fields of Target under another name, and could leave its sampling unstated, as a definition in
    // Target cannot.
    private static JsonElement Renamed(JsonElement root, bool unsampled)
    {
        using var buffer = new MemoryStream();
        using (var writer = new Utf8JsonWriter(buffer))
        {
            writer.WriteStartObject();
            writer.WriteString("apiVersion", Target);
            foreach (var field in root.EnumerateObject())
                if (field.Name != "apiVersion") field.WriteTo(writer);
            if (unsampled) writer.WriteString("sampling", "scripted");
            writer.WriteEndObject();
        }
        return JsonElement.Parse(buffer.ToArray());
    }

    // What runs of a v1 design do differently in v3: where a response_loss limit is consumed, what an effect that
    // changed nothing makes of the arm, which rules may not share a phase and how a crash counts (ADR 0020).
    private static IEnumerable<string> Earlier(Experiment plan)
    {
        var faults = plan.Faults;
        for (int n = 0; n < faults.Count; n++)
        {
            var f = faults[n];
            if (f.Kind == "response_loss")
                yield return $"fault {n + 1} (response_loss): its limit is consumed when the write commits, not when "
                    + "the call is selected";
            else if (f.Kind is not ("fail" or "timeout" or "delay"))
                yield return $"fault {n + 1} ({f.Kind}): an arm where it changes nothing is Not Exercised, not Passed";
        }
        // A custom effect continues past its phase, so a later rule on the call may act in the same one: another custom
        // kind, or replace at dispatch.
        for (int i = 0; i < faults.Count; i++)
        {
            if (Experiment.IsBuiltIn(faults[i].Kind)) continue;
            for (int j = i + 1; j < faults.Count; j++)
                if (faults[j].Operation == faults[i].Operation
                    && (!Experiment.IsBuiltIn(faults[j].Kind) || faults[j].Kind == "replace")
                    && !FaultPhases.Apart(faults[i], faults[j], plan.MaxCalls))
                    yield return $"faults {i + 1} ({faults[i].Kind}) and {j + 1} ({faults[j].Kind}) on "
                        + $"{faults[i].Operation}: refused if both act in one phase of a call";
        }
        yield return Crashes;
    }

    // A perturb.dev/v2 plan as the profile definition that runs its case.
    private static Result Plan(JsonElement root, ReadOnlyMemory<byte> data)
    {
        if (root.TryGetProperty("cases", out _))
            throw new FormatException($"A {Semantic.Version} search of several cases is no one definition: migrate a "
                + "plan of each case.");
        var plan = SemanticPlan.Parse(data.Span);
        var fault = Semantic.Delivery(plan.Profile, plan.Case);
        var custom = Experiment.IsBuiltIn(fault.Kind) ? null : new HashSet<string>(StringComparer.Ordinal) { fault.Kind };
        var design = Experiment.Create(plan.Case, plan.Profile, $"Profile {plan.Profile} holds under case {plan.Case}",
            [fault], Semantic.Resolve(plan.Profile).Checks(plan.Case).Select(k => new Check("attested", Name: k)).ToArray(),
            plan.Trials, plan.Seed, customFaults: custom, deadlineMs: plan.DeadlineMs, apiVersion: Target,
            sampling: "scripted", profile: new ProfileCase(plan.Profile, plan.Case));
        return new(Semantic.Version, design, [Sampling, .. Earlier(design)]);
    }
}
