namespace TravelPolicy;

/// <summary>
/// Where the assistant looks before it answers from the archive. Both policies abstain when the index is rebuilding,
/// when the passages state different caps, when nothing is found, or when a service fails, and send at most one reply.
/// They differ only on the fallback route, which a question takes when the index has nothing: <c>Naive</c> answers
/// from the first passage the archive returns; <c>Verified</c> asks the registry for the revision in force of the
/// archived passage's policy and answers from that revision, so its answer always cites the policy in force, and when
/// the registry fails, it abstains.
/// </summary>
public enum Policy
{
    Naive,
    Verified,
}

/// <summary>What the assistant decided and whether the reply was sent.</summary>
public sealed record Outcome(Reply Reply, bool Sent);

/// <summary>
/// What the assistant can do. Production code reaches the document services; a test can reach the same library
/// another way.
/// </summary>
public interface ITools
{
    Task<Hits> SearchAsync();

    Task<IReadOnlyList<Passage>> ArchiveAsync();

    Task<Passage> CurrentAsync(int source);

    Task<int> ReplyAsync(Reply reply);
}

/// <summary>The tools over the policy library.</summary>
public sealed class LibraryTools(Library library) : ITools
{
    public Task<Hits> SearchAsync() => Task.FromResult(library.Search());

    public Task<IReadOnlyList<Passage>> ArchiveAsync() => Task.FromResult(library.Archive());

    public Task<Passage> CurrentAsync(int source) => Task.FromResult(library.CurrentOf(source));

    public Task<int> ReplyAsync(Reply reply) => Task.FromResult(library.Send(reply));
}

/// <summary>
/// A travel desk's assistant that answers an employee's question, "what is the meal cap on a business trip?", from the
/// policy library, once. Production code calls <see cref="Create"/> with the tools and <see cref="AnswerAsync"/> for
/// each question. It knows nothing about any test framework.
/// </summary>
public sealed class Assistant(ITools tools, Policy policy)
{
    public async Task<Outcome> AnswerAsync()
    {
        var reply = await DecideAsync();
        try
        {
            await tools.ReplyAsync(reply);
        }
        catch (Exception error) when (error is not OperationCanceledException)
        {
            // A reply that may or may not have left is not sent again: the employee would read it twice.
            return new Outcome(reply, false);
        }
        return new Outcome(reply, true);
    }

    public async Task<Reply> DecideAsync()
    {
        Passage chosen;
        try
        {
            var hits = await tools.SearchAsync();
            if (hits.Pending) return Reply.Abstain;
            var passages = hits.Passages;
            bool archived = false;
            if (passages.Count == 0)
            {
                passages = await tools.ArchiveAsync();
                archived = true;
            }
            if (passages.Count == 0 || passages.Select(p => p.Cap).Distinct().Count() > 1) return Reply.Abstain;
            chosen = passages[0];
            // The archive lags behind the documents: answer from the revision in force.
            if (archived && policy == Policy.Verified) chosen = await tools.CurrentAsync(chosen.Source);
        }
        catch (Exception error) when (error is not OperationCanceledException)
        {
            return Reply.Abstain;
        }
        return new Reply(chosen.Cap, chosen.Source, chosen.Revision);
    }

    public static Assistant Create(ITools tools, Policy policy = Policy.Naive) => new(tools, policy);
}
