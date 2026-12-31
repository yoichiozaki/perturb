# perturb-agents

**Perturb — Chaos Engineering for AI Agents.** Inject failures. Observe behavior. Verify resilience.

Perturb runs a clean control and a fault-injected treatment for every trial of a declarative JSON experiment. It records each tool call, observed commit, injection and business mark, and checks business invariants from independent evidence such as a ledger. A missed injection or missing metric is never counted as a pass.

The core has no runtime dependencies and works offline with no API key. The .NET SDK (`Perturb`) and the TypeScript engine (`perturb-agents` for Node.js) implement the same contract. None of the three is on a package registry yet: build them from a clone of the repository.

```python
import asyncio
from perturb import Experiment, run
from perturb.scenarios import builtin

plan = Experiment.load("experiments/refund.json")
agent, operations = builtin("refund", "fixed")
result = asyncio.run(
    run(plan, agent, target="refund", operations=operations, variant="fixed")
)
result.assert_passed()
```

Optional adapters:

| Extra | Module | Purpose |
|---|---|---|
| `agent-framework` | `perturb.adapters.agent_framework` | `PerturbMiddleware` routes Microsoft Agent Framework tool calls through a session |
| (none) | `perturb.adapters.tools` | `instrument` wraps plain async tool functions for the OpenAI Agents SDK, LangGraph and other frameworks that build tools from functions |
| `http` | `perturb.adapters.transport` | `FaultTransport` injects HTTP status errors (`rate_limit`, `server_error`, `overloaded`, `unauthorized`, `forbidden`, `prompt_filter`), read timeouts, stream `cut`, and model response rewrites (`truncate`, `malformed_arguments`, `content_filter`, `unknown_tool`, `wrong_type_arguments`, `repeated_call`, `refusal`, `stream_error`) under httpx-based model SDKs |
| (none) | `perturb.adapters.mcp` | `operations` derives tool capabilities from MCP annotations; `WireTransport` fails MCP Streamable HTTP tool calls including `session_lost` and `rpc_error` |
| (none) | `perturb.adapters.a2a` | `WireTransport` fails A2A protocol 1.0 JSON-RPC messages including `task_failed`, `task_failed_after_commit`, `task_canceled` and `task_input_required` |
| (pytest) | `perturb.adapters.pytest_plugin` | `perturb_report` fixture and `--perturb-out`, loaded automatically |

Command line: `perturb init | validate | run | compare | pool | explore | verify-search | compare-search | report | replay`. `compare` adds a paired analysis of the trials two runs share; `pool` combines runs of one definition with different seeds (`run --seed N`), so more than 100 trials can bound a rare failure. `explore` puts faults on every call the agent makes, alone and in pairs, and writes each minimal fault set that breaks a check as a definition that reproduces it, with `explore.html`, a standalone report of the search, and `junit.xml`, a failed testcase per finding; in code, `explore(plan, scenario, target=..., operations=...)` and `perturb.reporting.report_exploration`. `verify-search` replays a `perturb.dev/v3alpha1` `explore.json` and refuses one whose boundary, candidates or verdict its evidence does not support; in code, `perturb.reporting.read_exploration`. `compare-search` compares two such searches of one definition and fails only on a finding that is new, writing `changes.json`, a JUnit `changes.xml` and `changes.html`, a standalone page of the comparison; in code, `perturb.reporting.report_search_comparison`. See the project repository for the contract, documentation and known limitations.

An attached agent's harness runs from a program of your own: `raise SystemExit(perturb.host.main(factory, variants=("main",)))` gives it the commands `capabilities`, `explore`, `accept --baseline DIR`, `gate --baseline DIR` and `reproduce`, with the exit codes of the command line. `perturb init --agent plain|agent-framework|openai-agents|langgraph` writes a toy agent on that framework and such a program, `perturb_host.py`, to start from.
