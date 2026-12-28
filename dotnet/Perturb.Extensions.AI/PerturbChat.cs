using Microsoft.Extensions.AI;

namespace Perturb.Extensions.AI;

/// <summary>Wires the tool loop of an agent built on Microsoft.Extensions.AI through a harness arm (ADR 0037).</summary>
public static class PerturbChat
{
    /// <summary>
    /// The function-invoking chat client to build the agent on: it runs the tool loop over <paramref name="inner"/>,
    /// the model client, and routes every tool the model calls through the arm, so tool faults reach the agent the way
    /// <see cref="FunctionInvokingChatClient"/> reports any failed tool. Microsoft Agent Framework's
    /// <c>ChatClientAgent</c> uses a client that already invokes functions as it is. While the harness discovers the
    /// agent, the client offers the tools of the first request it sees and stops that request before the model.
    /// </summary>
    public static IChatClient Chat<TEnv>(this Wiring<TEnv> wiring, IChatClient inner)
    {
        ArgumentNullException.ThrowIfNull(wiring);
        ArgumentNullException.ThrowIfNull(inner);
        if (wiring.Discovering) wiring.Request();
        return new ToolInvoker<TEnv>(inner, wiring);
    }

    private sealed class Discovered() : Exception("Perturb stopped the request once it had seen the agent's tools.");

    private sealed class ToolInvoker<TEnv> : FunctionInvokingChatClient
    {
        private readonly Wiring<TEnv> wiring;
        private readonly Port? port;
        private readonly Dictionary<string, CommitProbe> commits;
        private readonly Dictionary<string, ToolFixture> fixtures;
        private bool offered;

        public ToolInvoker(IChatClient inner, Wiring<TEnv> wiring) : base(inner)
        {
            this.wiring = wiring;
            port = wiring.Discovering ? null : new Port(wiring.Trial);
            commits = wiring.Probes().ToDictionary(p => p.Key,
                p => (CommitProbe)(_ => ValueTask.FromResult(p.Value())), StringComparer.Ordinal);
            fixtures = wiring.Fixtures().ToDictionary(p => p.Key,
                p => (ToolFixture)((label, arguments) =>
                    p.Value(label, new Dictionary<string, object?>(arguments, StringComparer.Ordinal))),
                StringComparer.Ordinal);
        }

        public override Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages,
            ChatOptions? options = null, CancellationToken cancellationToken = default)
        {
            if (wiring.Discovering) throw Discover(options);
            return base.GetResponseAsync(messages, options, cancellationToken);
        }

        public override IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages, ChatOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            if (wiring.Discovering) throw Discover(options);
            return base.GetStreamingResponseAsync(messages, options, cancellationToken);
        }

        private Discovered Discover(ChatOptions? options)
        {
            if (!offered)
            {
                offered = true;
                wiring.Offer((options?.Tools ?? []).OfType<AIFunctionDeclaration>()
                    .Select(f => new Tool(f.Name, f.Description, f.JsonSchema)));
            }
            return new Discovered();
        }

        protected override async ValueTask<object?> InvokeFunctionAsync(FunctionInvocationContext context,
            CancellationToken cancellationToken)
        {
            if (port is null) return await base.InvokeFunctionAsync(context, cancellationToken).ConfigureAwait(false);
            string name = context.Function.Name;
            if (!port.Operations.TryGetValue(name, out var kind))
                throw port.Defect(new InvalidOperationException(
                    $"The model called '{name}', a tool the agent did not offer when Perturb discovered it."));
            var tool = PerturbTools.Wrap(port, context.Function, kind, commits.GetValueOrDefault(name),
                fixtures.GetValueOrDefault(name), wiring.Agent);
            return await tool.InvokeAsync(context.Arguments, cancellationToken).ConfigureAwait(false);
        }
    }
}
