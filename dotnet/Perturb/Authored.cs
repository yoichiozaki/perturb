using System.Runtime.CompilerServices;

namespace Perturb;

/// <summary>
/// The exceptions whose message Perturb's core wrote (ADR 0050). Such a message names labels and limits, never a
/// payload, so a summary prints it; any other exception's message can hold a prompt, a reply or customer data that a
/// test log or a JUnit file would keep, so a summary names only its type and the row's error keeps it in memory.
/// </summary>
internal static class Authored
{
    private static readonly ConditionalWeakTable<Exception, object> Marked = new();
    private static readonly object Mark = new();

    internal static T By<T>(T error) where T : Exception
    {
        Marked.AddOrUpdate(error, Mark);
        return error;
    }

    /// <summary>An exception as a summary states it: the message only when the core wrote it.</summary>
    internal static string Cause(Exception error) => Marked.TryGetValue(error, out _)
        ? $"{error.GetType().Name}: {error.Message}"
        : $"{error.GetType().Name} (message not shown; read the row's error)";
}
