using System.Text.Json;
using Microsoft.Extensions.AI;

namespace Perturb.Extensions.AI;

/// <summary>Reads the current version of a system of record, for example a ledger length or row version.</summary>
public delegate ValueTask<object?> CommitProbe(CancellationToken cancellationToken);

/// <summary>
/// Builds the wrong answer a <c>Read</c> tool returns under a <c>replace</c> fault, in the tool's own shape, from the
/// fault's label and the call's arguments.
/// </summary>
public delegate object? ToolFixture(string label, AIFunctionArguments arguments);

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
        IReadOnlyDictionary<string, CommitProbe>? commits = null, string agent = "agent") =>
        Wrap(trial, tools, commits, new Dictionary<string, ToolFixture>(), agent);

    /// <summary>
    /// Wrap each tool as the overload without fixtures does, except that a <c>replace</c> fault on a tool named in
    /// <paramref name="fixtures"/> returns the fixture's payload instead of the fault's label. The payload is
    /// serialized with the tool's own <see cref="AIFunction.JsonSerializerOptions"/>, as a real result is, so the model
    /// sees a realistic stale or wrong answer; its type must be one those options can serialize, such as the type the
    /// tool returns. Every fixture must name a <c>Read</c> operation. A fixture that throws, or a payload the options
    /// cannot serialize, is a host defect: the arm ends as Infrastructure Error.
    /// </summary>
    public static IReadOnlyList<AIFunction> Instrument(this Trial trial, IEnumerable<AIFunction> tools,
        IReadOnlyDictionary<string, CommitProbe>? commits, IReadOnlyDictionary<string, ToolFixture> fixtures,
        string agent = "agent")
    {
        ArgumentNullException.ThrowIfNull(trial);
        ArgumentNullException.ThrowIfNull(fixtures);
        foreach (var name in fixtures.Keys.Order(StringComparer.Ordinal))
        {
            if (!trial.Operations.TryGetValue(name, out var kind))
                throw new ArgumentException($"A fixture needs a Read operation; '{name}' is not registered.", nameof(fixtures));
            if (kind != OperationKind.Read)
                throw new ArgumentException($"A fixture needs a Read operation; '{name}' is a {kind}.", nameof(fixtures));
        }
        return Wrap(trial, tools, commits, fixtures, agent);
    }

    private static AIFunction[] Wrap(Trial trial, IEnumerable<AIFunction> tools,
        IReadOnlyDictionary<string, CommitProbe>? commits, IReadOnlyDictionary<string, ToolFixture> fixtures,
        string agent)
    {
        ArgumentNullException.ThrowIfNull(trial);
        ArgumentNullException.ThrowIfNull(tools);
        Experiment.ValidateLabel(agent);
        commits ??= new Dictionary<string, CommitProbe>();
        var list = tools.ToArray();
        foreach (var tool in list)
            if (!trial.Operations.ContainsKey(tool.Name))
                throw new ArgumentException($"Register tool '{tool.Name}' with the Perturb scenario.", nameof(tools));
        foreach (var name in commits.Keys.Order(StringComparer.Ordinal))
        {
            if (!trial.Operations.TryGetValue(name, out var kind))
                throw new ArgumentException($"A commit probe needs a Write operation; '{name}' is not registered.", nameof(commits));
            if (kind != OperationKind.Write)
                throw new ArgumentException($"A commit probe needs a Write operation; '{name}' is a {kind}.", nameof(commits));
        }
        var missing = list.Select(t => t.Name).Distinct(StringComparer.Ordinal)
            .Where(name => trial.Operations[name] == OperationKind.Write && !commits.ContainsKey(name))
            .Order(StringComparer.Ordinal).ToArray();
        if (missing.Length > 0)
            throw new ArgumentException($"Provide a commit probe for {string.Join(", ", missing)}.", nameof(commits));
        var port = new Port(trial);
        return list.Select(tool => Wrap(port, tool, trial.Operations[tool.Name], commits.GetValueOrDefault(tool.Name),
            fixtures.GetValueOrDefault(tool.Name), agent)).ToArray();
    }

    // One tool through the port; a write needs its probe.
    internal static AIFunction Wrap(Port port, AIFunction tool, OperationKind kind, CommitProbe? probe,
        ToolFixture? fixture, string agent) => new PerturbFunction(port, tool, kind, probe, fixture, agent);

    private sealed class PerturbFunction(Port port, AIFunction inner, OperationKind kind, CommitProbe? probe,
        ToolFixture? fixture, string agent) : DelegatingAIFunction(inner)
    {
        protected override async ValueTask<object?> InvokeCoreAsync(AIFunctionArguments arguments,
            CancellationToken cancellationToken)
        {
            try
            {
                return kind switch
                {
                    OperationKind.Call => await port.CallAsync(Name, Invoke, agent, cancellationToken: cancellationToken)
                        .ConfigureAwait(false),
                    OperationKind.Read => await port.ReadAsync(Name, Invoke, Replacement, agent,
                            cancellationToken: cancellationToken)
                        .ConfigureAwait(false),
                    _ => await port.WriteAsync(Name, Write, agent, cancellationToken: cancellationToken)
                        .ConfigureAwait(false),
                };
            }
            catch (ExperimentStoppedException)
            {
                // The function loop turns exceptions into tool errors and keeps going; stop it instead.
                // Outside FunctionInvokingChatClient, rethrow immediately so non-instrumented follow-up code stops.
                if (FunctionInvokingChatClient.CurrentContext is { } context)
                {
                    context.Terminate = true;
                    return "Perturb stopped the experiment.";
                }
                throw;
            }

            Task<object?> Invoke(CancellationToken token) => base.InvokeCoreAsync(arguments, token).AsTask();

            // Shape the payload like a serialized function result, as AIFunctionFactory returns.
            object? Replacement(string label)
            {
                object? value = fixture is null ? label : fixture(label, arguments);
                return value is null
                    ? null
                    : JsonSerializer.SerializeToElement(value, JsonSerializerOptions.GetTypeInfo(value.GetType()));
            }

            async ValueTask<object?> Observe(CancellationToken token)
            {
                try { return await probe!(token).ConfigureAwait(false); }
                catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
                catch (ExperimentStoppedException) { throw; }
                catch (Exception error) { throw port.Defect(error); }
            }

            // Whether a write whose tool threw changed state, or null when the probe cannot tell.
            async ValueTask<bool?> Settled(object? before, CancellationToken token)
            {
                try { return !Equals(before, await probe!(token).ConfigureAwait(false)); }
                catch (OperationCanceledException) when (token.IsCancellationRequested) { throw; }
                catch (ExperimentStoppedException) { throw; }
                catch (Exception) { return null; }
            }

            async Task<Receipt<object?>> Write(CancellationToken token)
            {
                var before = await Observe(token).ConfigureAwait(false);
                object? result;
                try { result = await Invoke(token).ConfigureAwait(false); }
                catch (Exception error) when (error is not ExperimentStoppedException &&
                    !(error is OperationCanceledException && token.IsCancellationRequested))
                {
                    return Receipt<object?>.Failed(error, await Settled(before, token).ConfigureAwait(false));
                }
                var after = await Observe(token).ConfigureAwait(false);
                bool committed;
                try { committed = !Equals(before, after); }
                catch (Exception error) { throw port.Defect(error); }
                return new(result, committed);
            }
        }
    }
}
