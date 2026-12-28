# Adoption review log

The [adoption track](../../ROADMAP.md#adoption--attach-the-agent-you-already-have) makes Perturb usable on an agent that a team already runs. Each slice records its decisions, measurements, findings, review, negative controls, open risks, commands and qualification here.

## Slice 1: attach an existing agent

**Decisions.**
- [ADR 0037](../adr/0037-attach-an-existing-agent.md): the harness takes the production factory, a fresh environment per arm and the request handler. Rules measure the environment; goals judge controls only. A tool's kind comes from a commit probe, `reads`, a stale fixture, `calls` or the framework's metadata, in that order, and otherwise it is an opaque call.
- The search runs in two stages: every fault alone at every operation, seams included, and then tool faults combined with the budget left, while the seams pass through. A fault set is reported once across the stages, and findings are grouped by the rules they broke, the operation of their last fault and whether a fault went unhandled.
- Python wires the model and plain tools with the adapter functions `wire_model` and `wire_tools`, because the core may not import adapters and Python has no extension methods; its Agent Framework driver adds middleware through the core's `instrument` hook. C# wires inside the factory: `wiring.Model` (in `Perturb.Adapters`), `wiring.Chat` (a `FunctionInvokingChatClient` subclass in `Perturb.Extensions.AI`) and the core `wiring.Tool`.
- C# discovery sends one request, which the chat client stops before the model; Python reads the agent's tools without a request.
- Both scripted models decode a tool result that is a JSON string literal.

**Measured.**
- Reference application A, offline: naive 17 findings in 4 groups (55 and 94 candidates), guarded 3 in 1 group (55 and 113), enforced none (55 and 113). Python and C# print the same summaries byte for byte.
- The Perturb side of each reference suite: 51 non-blank lines of Python and 35 of C#, with no line in the application.
- The seven reference tests take about 4 s in C# and 38 s in Python.

**Found.**
- String tool results reached the C# model as JSON and the Python model raw, so one script took different paths. Both scripted models now decode them.
- The C# reference host did not retry an injected timeout, because it excluded `OperationCanceledException` by type. It now filters on the caller's token, and the guide says so.
- The fitness gate refused a Python core that imported adapters, and the API gate refused the extension's reference to `Microsoft.Extensions.Logging.Abstractions`, which `FunctionInvokingChatClient`'s constructor names. The first moved the wiring into adapter functions; the second is allowed with its reason, since Microsoft.Extensions.AI depends on that package.
- The Agent Framework driver's `TypeVar` `E` was recorded in the API snapshot as a public constant; it is `EnvT` now.

**Review.** A code review of the staged slice found two issues, both fixed:
- C# accepted a count rule with neither `atMost` nor `atLeast`. It checked such a rule as "at least 1", so "a customer is charged at most once" passed with two charges, while Python ended the arm as Infrastructure Error. C# now refuses the unbounded count in the same way, and a count of 2 is a test case in both SDKs.
- The summary named an injected fault that escaped the agent by its exception type, `Injected` in Python and `InjectedFault` in C#. Both now print `error: injected fault`, and both SDKs test it.

**Negative controls.**
- 7 Python controls on `harness.py`: a seam faulted in every stage, an agent reused across arms, a fault set reported twice, groups that ignore an unhandled fault, a second stage with the whole budget, goals judging treatments, and an unbounded count accepted as a predicate.
- 4 adapter controls with the selector `harness`: the driver's kind routing and tool offer, the scripted model's decoding and the model wiring in a stage that leaves the model out.
- 8 C# controls on `Harness.cs`, `HarnessReports.cs` and `ScriptedModel.cs`, the counterparts of the Python ones and of the decoding.
- 4 controls in `CHAT_DOTNET`: discovery that reaches the model, an unknown tool that runs instead of ending the arm, a tool offer without descriptions and schemas, and the model wiring.
- All 23 are caught, each run on its own. That makes 435 in total (225 Python, 210 C#).

**Open risks.**
- Only the model and function tools are wired. An MCP tool, an A2A call or a second agent runs unobserved, or ends the arm as Infrastructure Error if it reaches a tool that was not offered.
- C# discovery runs whatever the host does before its first model request once outside any arm.
- A group can hold findings with different causes; the summary says so.

**Commands.**

```sh
python -m pytest -q python/tests/test_harness.py                                       # with PYTHONPATH=python
python -m pytest -q integrations/agents/test_adapters.py -k harness                   # with PYTHONPATH=python;integrations/agents
python -m pytest -q reference/support/python/tests    # with PYTHONPATH=python;reference/support/python;reference/support/python/tests
dotnet test dotnet/Perturb.Tests -c Release --filter "FullyQualifiedName~Perturb.Tests.HarnessTests"
dotnet test dotnet/Perturb.Extensions.AI.Tests -c Release --filter "FullyQualifiedName~HarnessTests"
dotnet test reference/support/dotnet/TelcoSupport.Tests
python conformance/fitness.py
python scripts/qualify.py            # in a fresh clone
```

**Qualification.** In a fresh clone of `251d611`, this slice with the first design of the parallel CI jobs, `python scripts/qualify.py` passed every gate in 2,429 s on Windows (.NET SDK 10.0.405, Python 3.13.17), about 48 minutes before; the mutation gate rejected 117 of 117 Python mutations and 182 of 182 C# ones, and the adapters' controls 108 of 108 Python, 24 of 24 C# HTTP and 4 of 4 C# chat wiring mutations. At `de736d3` the ten CI jobs ran every gate on Windows and Linux ([run 52236424569](https://github.com/yoichiozaki/perturb/actions/runs/52236424569)).

**Next acceptance test.** Reference application B (purchase approval) in both languages: the naive approver overspends after a lost approval reply, the guarded one after a stale budget read, and the enforced one passes, with identical summaries.
