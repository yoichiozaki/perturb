using System.Globalization;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Perturb;

/// <summary>A fixed cohort of control/treatment pairs. Each group is one run, not an assertion about its outcome.</summary>
internal sealed partial record Campaign(string ApiVersion, string Name, string Definition, Campaign.SystemId System,
    Campaign.DatasetId Dataset, string Sampling, int Tolerance, int Confidence, string Stopping, string Exclusions,
    IReadOnlyList<Campaign.Cell> Cells)
{
    internal sealed record SystemId(string Id, string Revision);
    internal sealed record DatasetId(string Id, string Version);
    internal sealed record Cell(string Task, int Replicate, int Seed, int Trial);
    internal sealed record ObservedCell(string Task, int Replicate, int Seed, int Trial, string Outcome);
    internal sealed record Counts(int Planned, int Evaluated, int Failed);
    internal sealed record Report(string ApiVersion, string Name, string Plan, IReadOnlyList<ObservedCell> Cells,
        Counts Counts, Assurance Assurance, string Verdict, IReadOnlyList<string> Reasons)
    {
        internal string ToJson() => JsonSerializer.Serialize(this, Run.Json.Contract<Report>());
    }

    private const string Version = "perturb.dev/campaign/v1alpha1";
    internal const int ByteLimit = 16 * 1024 * 1024;
    private const int MaxCells = 100_000;

    internal static Campaign Create(Experiment experiment, IReadOnlyList<string> tasks, int replicates,
        SystemId system, DatasetId dataset)
    {
        if (experiment.Sampling != "independent" || experiment.Tolerance is not int bound
            || experiment.Confidence is not int confidence)
            throw new FormatException("A campaign requires independent sampling with a tolerance.");
        if (replicates is < 1 or > 1000 || tasks.Count < 1 || tasks.Count > MaxCells / experiment.Trials / replicates)
            throw new FormatException("Plan 1 to 1000 replicates and at most 100000 cells.");
        List<Cell> cells = [];
        int seed = experiment.Seed;
        foreach (string task in tasks)
            for (int replicate = 1; replicate <= replicates; replicate++, seed++)
                for (int trial = 1; trial <= experiment.Trials; trial++)
                    cells.Add(new(task, replicate, seed, trial));
        return new Campaign(Version, experiment.Name, Digest(experiment.Definition(redact: true), design: true),
            system, dataset, "independent", bound, confidence, "fixed", "none", cells).Validate();
    }

    internal byte[] ToJson() => JsonSerializer.SerializeToUtf8Bytes(this, Run.Json.Contract<Campaign>());

    internal static Campaign Parse(ReadOnlySpan<byte> data)
    {
        // Run.Json disallows duplicates, unmapped members, nulls and missing constructor arguments recursively.
        if (data.Length > ByteLimit || data.Count((byte)'{') > MaxCells + 3
            || data.Count((byte)'[') > 1 || data.Count((byte)',') > MaxCells * 4 + 12)
            throw new FormatException("Oversized campaign plan.");
        return JsonSerializer.Deserialize(data, Run.Json.Contract<Campaign>())?.Validate()
            ?? throw new FormatException("Expected a campaign plan.");
    }

    [GeneratedRegex(@"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\z")]
    private static partial Regex Alias();

    [GeneratedRegex(@"\Asha256:[0-9a-f]{64}\z")]
    private static partial Regex Fingerprint();

    private Campaign Validate()
    {
        Experiment.ValidateLabel(Name);
        if (ApiVersion != Version || !Fingerprint().IsMatch(Definition)
            || !Alias().IsMatch(System.Id) || !Alias().IsMatch(System.Revision)
            || !Alias().IsMatch(Dataset.Id) || !Alias().IsMatch(Dataset.Version)
            || Sampling != "independent" || Tolerance is < 10 or > 9999 || Confidence is < 5000 or > 9999
            || Stopping != "fixed" || Exclusions != "none" || Cells.Count is < 1 or > MaxCells)
            throw new FormatException("Invalid campaign plan.");
        HashSet<Cell> keys = [];
        foreach (var cell in Cells)
        {
            if (cell is null || !Alias().IsMatch(cell.Task) || cell.Replicate is < 1 or > 1000
                || cell.Seed is < 0 or > 1_000_000 || cell.Trial is < 1 or > 100 || !keys.Add(cell))
                throw new FormatException("Invalid campaign cell.");
        }
        return this;
    }

    private static readonly string[] ReasonOrder =
        ["absent", "duplicated", "revision", "system", "dataset", "definition", "control", "exposure", "excluded", "task"];

    // Stream through validated records: retaining every run could cost 128 MiB per group.
    internal Report Verify(IEnumerable<Run> runs, CancellationToken token)
    {
        var evidence = Cells.ToDictionary(c => c, _ => (Outcome: (string?)null, Evaluated: false));
        HashSet<string> reasons = [];
        string? variant = null;
        Registered? registered = null;
        KeyValuePair<string, string>[]? host = null;
        bool mixed = false;
        bool violation = false;
        HashSet<string> receipts = [];
        HashSet<int> residues = [];
        bool repeated = false;
        foreach (var run in runs)
        {
            token.ThrowIfCancellationRequested();
            if (run.ApiVersion != Experiment.V3)
                throw new FormatException($"Campaigns require {Experiment.V3} records.");
            // Also detect duplicates when a record contributes no planned treatments.
            if (!receipts.Add(Receipt(run))) reasons.Add("duplicated");
            var manifest = run.Manifest;
            var labels = manifest.Where(p => !p.Key.StartsWith("perturb.", StringComparison.Ordinal)
                && p.Key is not ("campaign" or "task" or "replicate" or "system" or "revision" or "dataset"
                    or "excluded" or "exclusion")).OrderBy(p => p.Key, StringComparer.Ordinal).ToArray();
            if (host is null) (variant, registered, host) = (run.Variant, run.Registered, labels);
            else if (variant != run.Variant || !Equals(registered, run.Registered) || !host.SequenceEqual(labels))
                mixed = true;

            bool valid = true;
            void Require(bool matches, string reason)
            {
                if (matches) return;
                valid = false;
                reasons.Add(reason);
            }
            Require(manifest.GetValueOrDefault("campaign") == Name, "task");
            Require(manifest.GetValueOrDefault("revision") == System.Revision, "revision");
            Require(manifest.GetValueOrDefault("system") == System.Id, "system");
            Require(manifest.GetValueOrDefault("dataset") == $"{Dataset.Id}@{Dataset.Version}", "dataset");
            Require(!manifest.ContainsKey("excluded") && !manifest.ContainsKey("exclusion"), "excluded");
            Require(run.Name == Name && run.Sampling == Sampling && run.Tolerance == Tolerance
                && run.Confidence == Confidence && Digest(run.ExecutableDesign(), design: true) == Definition, "definition");

            string task = manifest.GetValueOrDefault("task") ?? "";
            string? text = manifest.GetValueOrDefault("replicate");
            if (!int.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out int replicate)
                || text != replicate.ToString(CultureInfo.InvariantCulture))
                replicate = 0;
            int seed = Pool.Seed(run);
            if (!residues.Add(seed % 10000)) repeated = true;
            int rules = run.Design.GetProperty("faults").GetArrayLength();
            // Run.Parse checks trial order and requires a treatment exactly when its control passed.
            foreach (var row in run.Results)
            {
                if (row.Outcome == "Failed") violation = true;
                if (row.Arm == "control" && row.Outcome == "Passed") continue;
                var cell = new Cell(task, replicate, seed, row.Trial);
                bool planned = evidence.TryGetValue(cell, out var previous);
                if (!planned) reasons.Add("task");
                bool interrupted = row.Outcome is "Aborted" or "Infrastructure Error";
                if (interrupted) reasons.Add("excluded");
                if (row.Arm == "control")
                {
                    reasons.Add("control");
                    continue;
                }
                bool evaluated = false;
                if (!interrupted)
                {
                    if (Runner.Exposed([row], rules) == 0) reasons.Add("exposure");
                    else if (!Statistics.Evaluable(run, row)) reasons.Add("excluded");
                    else evaluated = valid;
                }
                if (planned) evidence[cell] = previous.Outcome is null ? (row.Outcome, evaluated) : ("duplicated", false);
            }
        }

        if (mixed) reasons.Add("system");
        int evaluatedCount = 0, failed = 0;
        List<ObservedCell> observations = new(Cells.Count);
        foreach (var cell in Cells)
        {
            var (outcome, evaluated) = evidence[cell];
            outcome ??= "absent";
            if (outcome is "absent" or "duplicated") reasons.Add(outcome);
            if (evaluated && !mixed)
            {
                evaluatedCount++;
                if (outcome == "Failed") failed++;
            }
            observations.Add(new(cell.Task, cell.Replicate, cell.Seed, cell.Trial, outcome));
        }
        var assurance = Assurance.Evaluate(Tolerance, Confidence, Cells.Count, evaluatedCount, failed, null,
            violation ? "violation" : reasons.Count == 0 ? "passed" : "incomplete", repeated);
        string[] ordered = reasons.Count == 0 && assurance.Reason is { } reason ? [reason] : [.. ReasonOrder.Where(reasons.Contains)];
        return new("perturb.dev/campaign-result/v1alpha1", Name,
            Digest(JsonSerializer.SerializeToElement(this, Run.Json.Contract<Campaign>())), observations,
            new(Cells.Count, evaluatedCount, failed), assurance, assurance.Verdict, ordered);
    }

    // Include provenance. Normalize the two host-controlled maps and the design, then stream the typed
    // document into the hash rather than materializing another copy of a potentially large record.
    private static string Receipt(Run run)
    {
        var canonical = run with
        {
            Design = run.ExecutableDesign(),
            Manifest = run.Manifest.OrderBy(p => p.Key, StringComparer.Ordinal).ToDictionary(),
            Results = [.. run.Results.Select(row => row with
            {
                Metrics = row.Metrics.OrderBy(p => p.Key, StringComparer.Ordinal).ToDictionary()
            })]
        };
        using var hash = SHA256.Create();
        using var stream = new CryptoStream(Stream.Null, hash, CryptoStreamMode.Write);
        JsonSerializer.Serialize(stream, canonical, Run.Json.Contract<Run>());
        stream.FlushFinalBlock();
        return Convert.ToHexStringLower(hash.Hash!);
    }

    // Only the root seed and trials belong to the cohort rather than the executable definition.
    private static string Digest(JsonElement value, bool design = false)
    {
        using var buffer = new MemoryStream();
        using (var writer = new Utf8JsonWriter(buffer)) Sorted(writer, value, design);
        return "sha256:" + Convert.ToHexStringLower(SHA256.HashData(buffer.GetBuffer().AsSpan(0, (int)buffer.Length)));

        static void Sorted(Utf8JsonWriter writer, JsonElement item, bool omit)
        {
            if (item.ValueKind == JsonValueKind.Object)
            {
                writer.WriteStartObject();
                foreach (var member in item.EnumerateObject().OrderBy(p => p.Name, StringComparer.Ordinal))
                {
                    if (omit && member.Name is "seed" or "trials") continue;
                    writer.WritePropertyName(member.Name);
                    Sorted(writer, member.Value, false);
                }
                writer.WriteEndObject();
            }
            else if (item.ValueKind == JsonValueKind.Array)
            {
                writer.WriteStartArray();
                foreach (var entry in item.EnumerateArray()) Sorted(writer, entry, false);
                writer.WriteEndArray();
            }
            else item.WriteTo(writer);
        }
    }
}
