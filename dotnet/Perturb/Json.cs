using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.Json.Serialization.Metadata;

namespace Perturb;

// Generated contracts keep the SDK working where reflection-based serialization is off: trimmed and Native AOT apps,
// and any app that sets JsonSerializerIsReflectionEnabledByDefault to false.
[JsonSerializable(typeof(Experiment.Document))]
[JsonSerializable(typeof(Exploration.Document), TypeInfoPropertyName = "ExplorationDocument")]
[JsonSerializable(typeof(Run))]
[JsonSerializable(typeof(Run.Row))]
[JsonSerializable(typeof(Run.Record))]
[JsonSerializable(typeof(SemanticRun.Document), TypeInfoPropertyName = "SemanticDocument")]
[JsonSerializable(typeof(SemanticRun.Row), TypeInfoPropertyName = "SemanticRow")]
[JsonSerializable(typeof(SemanticPlan))]
[JsonSerializable(typeof(SemanticSearch.Catalog))]
[JsonSerializable(typeof(SemanticSearch.SearchDocument))]
[JsonSerializable(typeof(Statistics))]
[JsonSerializable(typeof(Statistics.Signature))]
[JsonSerializable(typeof(Comparison))]
[JsonSerializable(typeof(Paired))]
[JsonSerializable(typeof(Pool))]
[JsonSerializable(typeof(Assurance))]
[JsonSerializable(typeof(Campaign))]
[JsonSerializable(typeof(Campaign.Report))]
[JsonSerializable(typeof(Campaign.Change))]
[JsonSerializable(typeof(Campaign.ComparisonSide))]
internal sealed partial class PerturbJson : JsonSerializerContext;

internal static class JsonContracts
{
    public static JsonSerializerOptions Generated(this JsonSerializerOptions options)
    {
        options.TypeInfoResolver = PerturbJson.Default;
        options.MakeReadOnly();
        return options;
    }

    public static JsonTypeInfo<T> Contract<T>(this JsonSerializerOptions options) =>
        (JsonTypeInfo<T>)options.GetTypeInfo(typeof(T));
}
