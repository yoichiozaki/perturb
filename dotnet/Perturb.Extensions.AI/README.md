# Perturb.Extensions.AI

Perturb fault injection for [Microsoft.Extensions.AI](https://learn.microsoft.com/dotnet/ai/microsoft-extensions-ai) tools. It works wherever an `AIFunction` runs through `FunctionInvokingChatClient`, including Microsoft Agent Framework `ChatClientAgent`.

```csharp
using Perturb;
using Perturb.Adapters;
using Perturb.Extensions.AI;

// Inside IScenario.ExecuteAsync(Trial trial, CancellationToken cancellationToken):
var tools = trial.Instrument(
    [
        AIFunctionFactory.Create(LookupOrder, name: "lookup_order"),
        AIFunctionFactory.Create(IssueRefund, name: "issue_refund"),
    ],
    commits: new Dictionary<string, CommitProbe> { ["issue_refund"] = _ => new(ledger.Count) });

// Model calls: every HTTP attempt, including SDK retries, is one "model" invocation.
var http = new HttpClient(new FaultHttpHandler(trial, new HttpClientHandler()));
```

- Register every tool name as a scenario operation (`Read`, `Write` or `Call`). An unregistered tool fails `Instrument`.
- A `Write` tool needs a commit probe. Perturb records a commit only when the probed version changes during the call, which is what makes `response_loss` after commit observable.
- An injected fault reaches the model as an ordinary tool error. A stopped arm sets `FunctionInvocationContext.Terminate` and the run ends `Aborted`.
- Pass `FaultHttpHandler.Faults` to `Runner` to enable `rate_limit` (429), `server_error` (500), `overloaded` (503), `cut`, which returns the real response with its body stopped halfway by an `HttpIOException`, `truncate`, which returns a Chat Completions or Responses result as if it had hit the output limit, `malformed_arguments`, which returns it with tool call arguments that do not parse, `content_filter`, which returns it as a completion that the content filter withheld, and `prompt_filter`, which answers as Azure OpenAI answers a filtered prompt: a 400 with code `content_filter`.

See `docs/integrations.md` in the repository for semantics and limits.
