# Attach an existing agent

When the agent already exists, you do not write the scenario: the harness writes it from the production factory ([ADR 0037](../adr/0037-attach-an-existing-agent.md)). You give it three things:

- `agent(environment, wiring)`: the factory that production uses, which builds the agent on the arm's fresh environment and builds the model client and tools through `wiring`;
- `environment()`: a function that builds a fresh system of record, such as an in-memory CRM. It may be a context manager, or have `aclose`/`close` (`IDisposable`/`IAsyncDisposable` in C#); the harness closes it after each arm. The harness follows each environment's and agent's identity and refuses one an earlier arm used; it refuses before any arm one whose identity it cannot follow: in Python a `dict`, a `list`, `None` or an instance with `__slots__` and no `__weakref__`, in C# `null` or a value type. Return an instance of a class of your own that holds it ([ADR 0047](../adr/0047-reproduce-what-is-stated.md));
- `send(agent, prompt)`: the host's request handler.

Then you register the tools and state the rules:

| Option | Meaning |
|---|---|
| `commits` / `Commits` | A probe per tool that writes, returning the version of the system of record: a write commits when the version changes during the call. |
| `reads` / `Reads` | Tools that only read. |
| `stale` / `Stale` | A read's stale answer, in the tool's own shape, returned under a `replace` fault. |
| `calls` / `Calls` | Tools that are opaque calls. |
| `invariant(text, measure)` | A rule that holds in every arm. `measure` reads the environment, never the answer, and returns a boolean, or with `at_most`/`at_least` a count; `None` makes the arm Inconclusive, and a count without a bound makes it Infrastructure Error. |
| `goal(text, measure)` | A rule that every control must satisfy, such as "the plan changes". Treatments are not judged by it, so an agent that stops safely under a fault is not penalized. |
| `id` | A rule's id names its metric. By default it is the text's ASCII words, `[A-Za-z0-9]+`, with only ASCII letters lowered, joined by hyphens up to 48 characters, with `rule-` before a leading digit; every other character, such as `İ` or the Kelvin sign, separates words. A text without an ASCII word needs an `id`. |
| `answers` / `Answers` | On by default: every arm must also satisfy "The request gets an answer", that is, `send` returns rather than raises. A request handler that raises its own exception after a fault, however its framework wraps the fault, is then a finding with the exception's type; turn it off for a handler that may raise by design. |

A tool is a `write` when it has a commit probe, a `read` when it is in `reads` or has a stale fixture, a `call` when it is in `calls`, a `read` when the framework's metadata says it only reads, and otherwise an opaque `call`. `capabilities()` builds one agent outside any arm and reports each tool, how it was registered, the faults that can reach it, and the gaps, such as a tool that may write but has no probe.

## Wire the agent

How the factory wires the agent:

| | Python | C# |
|---|---|---|
| Model over HTTP | `wire_model(wiring, transport)` from `perturb.adapters.transport`, for httpx or httpx2 | `wiring.Model(handler)` from `Perturb.Adapters` |
| Agent Framework tools | `perturb.adapters.agent_framework.attach`, which reads the agent's function tools and adds its middleware | `wiring.Chat(client)` from `Perturb.Extensions.AI`, which also serves any Microsoft.Extensions.AI pipeline |
| Plain tool functions | `wire_tools(wiring, functions)` from `perturb.adapters.tools` | `wiring.Tool(name, call)` |
| Offline model | `ScriptedModel(script)` from `perturb.adapters.scripted` | `ScriptedModel(script)` from `Perturb.Adapters` |

`wiring.discovering` is true while the harness builds the agent to find its tools; there is no session then, and the wired dependencies pass through. In every arm `wiring.faulted(operation)` is true and the adapters wrap their seams. In C#, discovery sends one request, which the chat client stops before it reaches the model. A tool that the agent did not offer during discovery ends any arm that calls it as Infrastructure Error.

A tool that another agent of the host calls, such as a billing agent's `charge`, names it: `wire_tools(wiring, functions, agent="billing")` or `wiring.Tool("charge", call, agent: "billing")`, or `Tool(..., agent="billing")` for an adapter of your own ([ADR 0056](../adr/0056-harness-cases.md)). Its calls are recorded under that agent, so a fault names that agent's call; `capabilities()` shows `by billing` beside the tool, and a finding's trigger says `response_loss on charge #1 by billing`. The name is a label, like an operation's.

## Explore and reproduce

`explore(prompt, budget=256, depth=2)` runs the request once without faults and then searches it in one `perturb.dev/v3alpha1` exploration ([ADR 0056](../adr/0056-harness-cases.md)): every fault alone at every call, including the model's own fault kinds, and the tools' faults combined up to `depth`. A seam's faults, such as the model's, are tried only alone ([ADR 0054](../adr/0054-operations-tried-alone.md)). It returns a search whose `summary()` groups the findings by the rules they broke and the operation of their last fault, and lists each finding's fault set, violated rules, observed steps and hints. It ends with what the search covered, such as `Searched 136 candidates of up to 2 faults, trying faults on model only alone; complete.`; when the budget, a stop or the size limit ended it, `incomplete:` names the cause and how many discovered candidates were still pending. `search.exploration` (`search.Exploration`) is the core exploration.

When the request fails without faults, nothing is explored, and the summary says why from the first failing control: the rules it broke, its last steps and its exception with the message, ending with "Run the prompt without faults to debug it." The message appears only in that text, never in a written file. `write(directory)` writes `explore.json`, `explore.html`, `junit.xml` and `finding-N.json`, a `perturb.dev/v3alpha1` definition, for each finding, which `reproduce(path, prompt)` runs again as a regression test: it fails while the defect is there and passes once the agent handles the fault. A goal is a `min` check that judges only controls ([ADR 0053](../adr/0053-checks-that-judge-only-controls.md)), so `perturb verify-search` re-verifies a harness search and `perturb compare-search` compares two of them in a pull request ([guide](explore.md#compare-two-searches-in-a-pull-request)).

Before any request, `reproduce` refuses a definition that judges a rule otherwise than the harness states it, such as a weaker bound, a rule or goal it omits, a check no rule states or a different `answers`, naming the rule; `historical=True` (`historical: true`) judges the definition's checks as saved instead. A `perturb.dev/v1` finding written before 2.0, whose goal is the host's evaluator, runs only that way. C# reads the file as the command line reads a definition, at most 64 KiB of UTF-8 without a byte order mark. A finding's steps name the call each injection belongs to, so the lost reply of a deferred write is the write's. `run(prompt, faults=...)` runs chosen faults. `assert_passed()` (`AssertPassed()`) raises unless the verdict is passed.

`attach(..., manifest={"model": "gpt-4.1"})` (`HarnessOptions.Manifest`) labels every run and exploration of the harness with what produced it, such as the model deployment or the prompt revision ([ADR 0052](../adr/0052-what-a-record-registered.md)). The harness validates it when it is attached, as the core does.

## Cases

A product has more than one request worth exploring. State each as a case, then explore without a prompt:

```python
harness.case("upgrade", "Please move me to the Unlimited plan.")
harness.case("refund", "I was charged twice last month.")
search = await harness.explore()
search.write("perturb-findings")
```

Each case is its own search with the whole budget, in the order the cases were stated; its definitions are named after the case and target the harness, so a later search of the same case compares with it. The search's verdict is the worst of the cases', its control passes only when every case's control passed, and `search.cases` (`search.Cases`) holds each case's search. Its findings and groups are the cases' in order, each numbered within its case, and the summary starts with `Perturb explored 2 cases of support (custom): violation.` and then prints each case's summary under `support, case upgrade`. `write(directory)` writes each case to a folder of its name, such as `perturb-findings/upgrade/explore.json`, claims every such folder before it writes any, and refuses a folder that holds `run.json`, `pool.json` or `explore.json` of its own.

A case name is a label: a letter, then up to 63 letters, digits, `_`, `.` or `-`. `case` refuses a name already stated, one that differs from another only in case, one that ends with a dot or is a Windows device name such as `con` or `lpt1`, and an empty prompt. The prompt is never recorded.

```csharp
var harness = Harness.Attach<Environment, AIAgent>(
    (env, wiring) => SupportAgent.Create(wiring.Chat(ModelClient(wiring.Model(new HttpClientHandler()))), env.Crm, policy),
    () => new Environment(),
    (agent, prompt, ct) => SupportAgent.HandleAsync(agent, prompt, policy, ct),
    new HarnessOptions<Environment>
    {
        Name = "support",
        Reads = ["get_customer", "get_current_plan", "check_eligibility"],
        Commits = new Dictionary<string, Func<Environment, object?>> { ["change_plan"] = env => env.Crm.Audit.Count },
    });
harness.Invariant("A request changes the plan at most once", env => env.Crm.Changes("cust-1"), atMost: 1);
harness.Goal("The plan changes to Unlimited", env => env.Crm.Customer("cust-1").Plan == "unlimited");
var search = await harness.ExploreAsync("Please move me to the Unlimited plan.");
Console.WriteLine(search.Summary());
search.Write("perturb-findings");
```

[`reference/support`](../../reference/support) is the complete example in both languages, offline, with three policies; both languages print the same summaries, which [`reference/support/expected`](../../reference/support/expected) holds.

## Retry filters

A host's retry filter must not exclude cancellation by exception type: an injected timeout in C# is a `TaskCanceledException` whose inner exception is a `TimeoutException`. Retry unless the caller's own token is cancelled.
