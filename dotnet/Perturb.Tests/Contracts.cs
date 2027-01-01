using System.Text.Json.Nodes;

namespace Perturb.Tests;

/// <summary>
/// One test definition in two contracts (ADR 0092): <see cref="Experiment.V3"/> states its sampling, which an earlier
/// contract refuses.
/// </summary>
internal static class Contracts
{
    /// <summary>The definition in <paramref name="version"/>, with scripted sampling in v3 alone.</summary>
    internal static string Under(string version, string definition)
    {
        var changed = JsonNode.Parse(definition)!.AsObject();
        changed["apiVersion"] = version;
        changed.Remove("sampling");
        if (Sampling(version) is { } sampling) changed["sampling"] = sampling;
        return changed.ToJsonString();
    }

    /// <summary>The sampling an <see cref="Experiment"/> built in code states for <paramref name="version"/>.</summary>
    internal static string? Sampling(string version) => version == Experiment.V3 ? "scripted" : null;
}
