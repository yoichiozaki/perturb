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
    public static IChatClient Chat<TEnv>(this Wiring<TEnv> wiring, IChatClient inner) => Chat(wiring, inner, null);

    /// <summary>
    /// <see cref="Chat{TEnv}(Wiring{TEnv}, IChatClient)"/>, with <paramref name="configure"/> to set the client up, as
    /// <c>client => client.AllowConcurrentInvocation = true</c>: when the client invokes the tool calls of one model
    /// answer at once, it runs them through the arm as one gather, in the model's order, so that <c>defer</c> can
    /// reorder them (ADR 0067); one after another, they stay ordinary calls.
    /// </summary>
    public static IChatClient Chat<TEnv>(this Wiring<TEnv> wiring, IChatClient inner,
        Action<FunctionInvokingChatClient>? configure)
    {
        ArgumentNullException.ThrowIfNull(wiring);
        ArgumentNullException.ThrowIfNull(inner);
        if (wiring.Discovering) wiring.Request();
        wiring.Gather();
        var client = new ToolInvoker<TEnv>(new Answers(inner), wiring);
        configure?.Invoke(client);
        return client;
    }

    private sealed class Discovered() : Exception("Perturb stopped the request once it had seen the agent's tools.");

    // Remembers the tool calls of each model answer, so that a call can find the others of its answer: the history a
    // function invocation sees is empty when the service keeps the conversation.
    private sealed class Answers(IChatClient inner) : DelegatingChatClient(inner)
    {
        private readonly System.Runtime.CompilerServices.ConditionalWeakTable<FunctionCallContent, FunctionCallContent[]>
            answers = [];

        public FunctionCallContent[]? Of(FunctionCallContent call) => answers.TryGetValue(call, out var all) ? all : null;

        public override async Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages,
            ChatOptions? options = null, CancellationToken cancellationToken = default)
        {
            var response = await base.GetResponseAsync(messages, options, cancellationToken).ConfigureAwait(false);
            Remember(response.Messages.SelectMany(m => m.Contents));
            return response;
        }

        public override async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages, ChatOptions? options = null,
            [System.Runtime.CompilerServices.EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            List<AIContent> contents = [];
            await foreach (var update in base.GetStreamingResponseAsync(messages, options, cancellationToken)
                .ConfigureAwait(false))
            {
                contents.AddRange(update.Contents);
                yield return update;
            }
            Remember(contents);
        }

        private void Remember(IEnumerable<AIContent> contents)
        {
            var calls = contents.OfType<FunctionCallContent>().Where(c => !c.InformationalOnly).ToArray();
            foreach (var call in calls) answers.AddOrUpdate(call, calls);
        }
    }

    private sealed class ToolInvoker<TEnv> : FunctionInvokingChatClient
    {
        private readonly Wiring<TEnv> wiring;
        private readonly Answers answers;
        private readonly Port? port;
        private readonly Dictionary<string, CommitProbe> commits;
        private readonly Dictionary<string, ToolFixture> fixtures;
        private bool offered;

        public ToolInvoker(Answers inner, Wiring<TEnv> wiring) : base(inner)
        {
            this.wiring = wiring;
            answers = inner;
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
            if (!AllowConcurrentInvocation)
                return await tool.InvokeAsync(context.Arguments, cancellationToken).ConfigureAwait(false);
            var (index, count) = Member(context);
            return await port.MemberAsync(context.Iteration, index, count,
                async _ => await tool.InvokeAsync(context.Arguments, cancellationToken).ConfigureAwait(false),
                cancellationToken).ConfigureAwait(false);
        }

        // The call's place among the calls of its model answer that this client invokes, and how many there are: a call
        // whose tool is missing or only declared is not invoked.
        private (int Index, int Count) Member(FunctionInvocationContext context)
        {
            var answer = answers.Of(context.CallContent);
            if (answer is null || answer.Length != context.FunctionCount
                || !ReferenceEquals(answer[context.FunctionCallIndex], context.CallContent))
                throw port!.Defect(new InvalidOperationException(
                    "Perturb did not find the model answer of a tool call."));
            var tools = (context.Options?.Tools ?? []).Concat(AdditionalTools ?? []).OfType<AIFunctionDeclaration>()
                .ToArray();
            var members = answer.Where(c => tools.FirstOrDefault(t => t.Name == c.Name) is AIFunction).ToList();
            return (members.FindIndex(c => ReferenceEquals(c, context.CallContent)), members.Count);
        }
    }
}
