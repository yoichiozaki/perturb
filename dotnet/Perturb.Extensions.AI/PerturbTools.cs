using System.Text.Json;
using Microsoft.Extensions.AI;

namespace Perturb.Extensions.AI;

/// <summary>Reads the current version of a system of record, for example a ledger length or row version.</summary>
public delegate ValueTask<object?> CommitProbe(CancellationToken cancellationToken);

/// <summary>Routes Microsoft.Extensions.AI tool invocations through a Perturb <see cref="Trial"/>.</summary>
public static class PerturbTools
{
    /// <summary>
    /// Wrap each tool so its invocations become trial operations named after the tool. Every tool must be a
    /// registered operation; an unregistered tool fails here rather than escaping observation. <c>Read</c> tools
    /// accept <c>replace</c> faults. A <c>Write</c> tool needs a commit probe; a write commits only when the probed
    /// version changes during the call. An injected fault reaches the model as an ordinary tool error, the way
    /// <see cref="FunctionInvokingChatClient"/> reports any failed tool. A stopped arm terminates the function loop.
    /// </summary>
    public static IReadOnlyList<AIFunction> Instrument(this Trial trial, IEnumerable<AIFunction> tools,
        IReadOnlyDictionary<string, CommitProbe>? commits = null, string agent = "agent")
    {
        ArgumentNullException.ThrowIfNull(trial);
        ArgumentNullException.ThrowIfNull(tools);
        commits ??= new Dictionary<string, CommitProbe>();
        var missing = trial.Operations.Where(o => o.Value == OperationKind.Write && !commits.ContainsKey(o.Key))
            .Select(o => o.Key).Order(StringComparer.Ordinal).ToArray();
        if (missing.Length > 0)
            throw new ArgumentException($"Provide a commit probe for {string.Join(", ", missing)}.", nameof(commits));
        return tools.Select(tool =>
        {
            if (!trial.Operations.TryGetValue(tool.Name, out var kind))
                throw new ArgumentException($"Register tool '{tool.Name}' with the Perturb scenario.", nameof(tools));
            return (AIFunction)new PerturbFunction(trial, tool, kind, commits.GetValueOrDefault(tool.Name), agent);
        }).ToArray();
    }

    private sealed class PerturbFunction(Trial trial, AIFunction inner, OperationKind kind, CommitProbe? probe,
        string agent) : DelegatingAIFunction(inner)
    {
        protected override async ValueTask<object?> InvokeCoreAsync(AIFunctionArguments arguments,
            CancellationToken cancellationToken)
        {
            try
            {
                return kind switch
                {
                    OperationKind.Call => await trial.CallAsync(Name, Invoke, agent).ConfigureAwait(false),
                    OperationKind.Read => await trial.ReadAsync(Name, Invoke, Replacement, agent)
                        .ConfigureAwait(false),
                    _ => await trial.WriteAsync(Name, Write, agent).ConfigureAwait(false),
                };
            }
            catch (ExperimentStoppedException)
            {
                // The function loop turns exceptions into tool errors and keeps going; stop it instead.
                // The trial remembers the stop and ends the arm Aborted.
                if (FunctionInvokingChatClient.CurrentContext is { } context) context.Terminate = true;
                return "Perturb stopped the experiment.";
            }

            async Task<object?> Invoke(CancellationToken token)
            {
                using var linked = CancellationTokenSource.CreateLinkedTokenSource(token, cancellationToken);
                return await base.InvokeCoreAsync(arguments, linked.Token).ConfigureAwait(false);
            }

            // Shape the label like a serialized function result, as AIFunctionFactory returns.
            object? Replacement(string label) =>
                JsonSerializer.SerializeToElement(label, JsonSerializerOptions.GetTypeInfo(typeof(string)));

            async Task<Receipt<object?>> Write(CancellationToken token)
            {
                var before = await probe!(token).ConfigureAwait(false);
                var result = await Invoke(token).ConfigureAwait(false);
                return new(result, !Equals(before, await probe(token).ConfigureAwait(false)));
            }
        }
    }
}
