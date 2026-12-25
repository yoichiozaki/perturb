# perturb-agents

**Perturb — Chaos Engineering for AI Agents.** Inject failures. Observe behavior. Verify resilience.

Perturb runs a clean control and a fault-injected treatment for every trial of a declarative JSON experiment. It records each tool call, observed commit, injection and business mark, and checks business invariants from independent evidence such as a ledger. A missed injection or missing metric is never counted as a pass.

The core has no runtime dependencies and works offline with no API key. A .NET SDK with the same contract is published separately as `Perturb`.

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
| `http` | `perturb.adapters.transport` | `FaultTransport` injects 429/500/503 and read timeouts under httpx-based model SDKs |
| (pytest) | `perturb.adapters.pytest_plugin` | `perturb_report` fixture and `--perturb-out`, loaded automatically |

Command line: `perturb init | validate | run | compare | pool | explore | report | replay`. `compare` adds a paired analysis of the trials two runs share; `pool` combines runs of one definition with different seeds (`run --seed N`), so more than 100 trials can bound a rare failure. `explore` puts faults on every call the agent makes, alone and in pairs, and writes each minimal fault set that breaks a check as a definition that reproduces it, with `explore.html`, a standalone report of the search; in code, `explore(plan, scenario, target=..., operations=...)` and `perturb.reporting.report_exploration`. See the project repository for the contract, documentation and known limitations.
