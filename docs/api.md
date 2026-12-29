# SDK and extension guide

This guide shows how to put an existing agent under a Perturb experiment in Python or C#, and in the [TypeScript preview](guide/scenarios.md#typescript-preview). It assumes you have run the [quickstart](../README.md#five-minute-experiment-no-api-key). The [contract](../spec/contract.md) gives the exact semantics.

You write a **scenario** and, optionally, wrap your framework with adapters. A scenario is one isolated run of your agent: it builds fresh state, runs the agent once and returns integer measurements from an independent source, such as a ledger count. Perturb calls it twice per trial: once as the **control**, without faults, and once as the **treatment**, with the experiment's faults armed. Each named dependency the agent touches is an **operation** with a capability:

| Capability | Meaning | Built-in faults it accepts |
|---|---|---|
| `read` | Returns information and changes nothing | `fail`, `timeout`, `delay`, `defer`, `replace` |
| `write` | Changes a system of record; the host can observe whether it committed | `fail`, `timeout`, `delay`, `defer`, `response_loss` |
| `call` | Anything else, such as a model request | `fail`, `timeout`, `delay`, `defer` |

Perturb rejects a fault that the operation cannot express before any trial runs. For example, `response_loss` on a `read` fails validation, because losing a reply only matters after a commit. `defer` acts only on work run at once through a gather ([concurrent calls](guide/scenarios.md#concurrent-calls)).

## Tasks

- [Attach an existing agent](guide/attach.md): let the harness write the scenario from your production factory, then explore and reproduce findings.
- [Run and write scenarios](guide/scenarios.md): run an experiment and write a scenario in Python, C# and TypeScript; concurrent calls, deadlines and provenance.
- [Tool adapters](guide/tools.md): put an agent's tools under the experiment with Agent Framework, Microsoft.Extensions.AI and plain functions.
- [Model HTTP faults](guide/model-http.md): inject the model provider's own failures into its HTTP traffic.
- [MCP tools](guide/mcp.md): operations from an MCP server's tools, and faults on its Streamable HTTP traffic.
- [Agents that call agents (A2A)](guide/a2a.md): faults on the messages an agent sends to other agents.
- [Attempt evidence (v3alpha1)](guide/attempts.md): name the call each commit belongs to, report exposure, and keep one effect per phase.
- [Facts and semantic evidence](guide/facts.md): obligations over facts, semantic evidence and semantic profiles.
- [Outages in virtual time](guide/time.md): take a failure domain down and bring it back on a virtual clock.
- [Explore faults](guide/explore.md): search the faults at every call, verify what a search covered, and gate a pull request on new findings.
- [Failure rates, comparisons and pools](guide/measure.md): state the failure rate a pass rules out, compare two runs and pool runs.
- [CI and the command line](guide/ci.md): exit codes, command-line arguments and output folders.
- [Extend Perturb](guide/extend.md): write an adapter, add a custom fault or an evaluator, and validate an extension.
