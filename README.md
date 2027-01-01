# Perturb — Chaos Engineering for AI Agents

**Inject failures. Observe behavior. Verify resilience.**

[Website](https://yoichiozaki.github.io/perturb/) · [Get started](https://yoichiozaki.github.io/perturb/docs/) · [SDK guide](https://yoichiozaki.github.io/perturb/docs/api/)

An agent tells the customer "refunded." The payment service committed the refund, but its acknowledgement never arrived. The agent retries with a fresh request, and the customer is refunded twice. The answer still looks correct.

Perturb finds this kind of defect before production. It runs your agent twice per trial: once normally (the **control**) and once with a fault injected at a precise point (the **treatment**), such as "lose the reply of the first refund after it commits." Then it checks business rules against independent evidence, such as the payment ledger, instead of the agent's answer. A trial in which the fault never fired, or the evidence is missing, is reported as such and never counted as a pass.

Perturb has native SDKs for **Python** and **C#** with one shared experiment format, and a preview engine for **TypeScript** on Node.js that reads the same definitions and writes the same records ([`typescript`](typescript/README.md)). No SDK needs another language, a server or an account.

**Works with:** Microsoft Agent Framework in both languages, the OpenAI SDKs and Azure OpenAI, run against live model deployments; the OpenAI Agents SDK in Python and JavaScript, LangGraph, Semantic Kernel, Microsoft Foundry prompt agents, Microsoft.Extensions.AI, the Model Context Protocol, the Agent2Agent protocol, OpenTelemetry and pytest, run offline with the real framework code and a scripted model. On a hosted agent service Perturb reaches the client-side tools and HTTP traffic only. LangChain agents outside LangGraph have not been tested. [Integrations](docs/integrations.md) has the details.

## What it shows on a real model

[`integrations/agents`](integrations/agents) holds a refund agent built on Microsoft Agent Framework, once in Python and once in C#. Its defects are seeded on purpose. Both versions read the same experiment files. The first two below ran against Azure OpenAI deployments, 20 trials per run.

- **Model outage** ([`model-outage.json`](integrations/agents/model-outage.json)). After a refund commits, the model API answers 429 three times, so the SDK gives up. The **broken** host then re-runs the whole turn; the **fixed** host stops and tells the customer what the ledger shows.
- **Lost acknowledgement** ([`ack-loss.json`](integrations/agents/ack-loss.json)). The reply of the first refund is lost after the refund commits. The **broken** variant sends a fresh idempotency key on every refund call and tells the model to retry failed tools. The **guarded** variant keeps that tool but tells the model to check the refund status before retrying, so only the model's behavior prevents a second refund. The **fixed** variant reuses one key per order, so the ledger rejects a second refund whatever the model does.
- **Stale status** ([`stale-status.json`](integrations/agents/stale-status.json)), not yet run on a live model. The acknowledgement is lost as above, and the first status check then answers `none`, as a replica that has not seen the refund would. The hosts give the adapter a fixture that returns that answer in the tool's own words. With the scripted model, the guarded variant refunds twice in every treatment and only the fixed variant passes: telling the model to check before retrying protects no better than the check.
- **Malformed call** ([`malformed-call.json`](integrations/agents/malformed-call.json)), offline only. The model's refund call arrives with arguments that do not parse. Agent Framework, the OpenAI Agents SDK and Semantic Kernel send an error back to the model, which retries. LangGraph drops the call and ends the run with no refund and no reply, unless the host answers invalid calls itself, as the fixed LangGraph host does ([malformed tool calls](docs/integrations.md#malformed-tool-calls)).
- **Repeated call** ([`repeated-call.json`](integrations/agents/repeated-call.json)), offline only. The model asks for the refund twice in one answer. Every framework runs both calls, so the **broken** tool refunds twice; the **fixed** tool's idempotency key makes the second a no-op. Every host gives the same record.
- **Filtered reply** ([`filtered-reply.json`](integrations/agents/filtered-reply.json)), offline only. The content filter withholds the reply after the refund. Agent Framework, LangGraph and Semantic Kernel hand the agent an empty reply, so the **broken** host answers nothing. The OpenAI Agents SDK raises, and the **broken** host's retry of the whole run refunds twice. The **fixed** hosts hand off on an empty reply as on an error ([filtered completions](docs/integrations.md#filtered-completions)).
- **Filtered prompt** ([`filtered-prompt.json`](integrations/agents/filtered-prompt.json)), offline only. The content filter rejects the prompt that carries the refund result, as when a tool result trips Prompt Shields. Every framework raises, each with its own exception, so the **broken** host runs the agent again and refunds twice; the **fixed** host tells the customer what the ledger shows ([filtered prompts](docs/integrations.md#filtered-prompts)).
- **Exploration** ([`safety.json`](integrations/agents/safety.json)), offline only. Each host, run with `--explore`, tries every single fault at every model request and tool call that its framework makes, and checks only that no order is refunded twice. On every framework the **broken** host refunds twice after a lost refund reply and after a filtered prompt that follows the refund. The OpenAI Agents SDK host also refunds twice after a filtered reply and after a refusal, and after a truncated one on the Responses API but not on Chat Completions. The **fixed** hosts pass every fault ([exploring through the frameworks](docs/integrations.md#exploring-through-the-frameworks)).
- **Tools over MCP**, offline only. With `--tools mcp`, both Agent Framework hosts take their tools from an MCP server through the framework's own MCP client, and register them from the server's annotations. Every experiment above gives the records it gives with function tools. The model reads different text, though: the .NET client hands it a failed tool's `isError` result as JSON, where Agent Framework Python raises an error ([tools over MCP](docs/integrations.md#tools-over-mcp)). With `--instrument server` the faults fail inside the server instead, which reports them as `isError` results or JSON-RPC errors; [`server-error.json`](integrations/agents/server-error.json) fails one refund call each way, and either way Agent Framework Python tells the model only `Error: Function failed.` ([tool errors over MCP](docs/integrations.md#tool-errors-over-mcp)).
- **MCP over HTTP** ([`session-lost.json`](integrations/agents/session-lost.json)), offline only. With `--transport http --instrument wire`, the hosts serve their tools over Streamable HTTP and Perturb fails the tool calls on the MCP client's own HTTP traffic. A lost reply ends Agent Framework Python's whole MCP connection, so the broken host's retry never reaches the server and the lost acknowledgement no longer shows its defect ([lost connections](docs/integrations.md#lost-connections)). When the server loses the session after running the refund, Agent Framework Python, with sessions, opens a new one and sends the refund again without telling the model, so even the **guarded** variant refunds twice; the .NET client keeps the dead session and no tool works after it ([lost sessions](docs/integrations.md#lost-sessions)). When the server answers a JSON-RPC error after running the refund (`rpc_error`), both clients keep the session and tell the model `Error: Function failed.`, and the broken host refunds again.
- **Agents that call agents** ([`task-failed.json`](integrations/agents/task-failed.json)), offline only. With `--tools a2a --instrument wire`, each refund tool is a remote agent that the model calls over the Agent2Agent protocol, and Perturb fails the messages on the A2A client's own HTTP traffic. Every experiment above gives the records it gives with function tools, except the malformed call, which never reaches the wire ([agents that call agents](docs/integrations.md#agents-that-call-agents)). When the payments agent fails the refund task without refunding, Agent Framework Python hands the model its own request as the agent's answer, with no error, so every variant tells the customer the refund went through and none refunds; the .NET client passes on the failure, and every variant refunds once ([failed delegations](docs/integrations.md#failed-delegations)). When the payments agent refunds and then asks for more input ([`task-input-required.json`](integrations/agents/task-input-required.json)), neither framework reports an error, so the **broken** host tells the customer what the run returned. The **fixed** host reads the task's state itself and hands off ([tasks that wait for input](docs/integrations.md#tasks-that-wait-for-input)).

What the batch below found:

- The broken variant refunded twice in all 20 treatments of every lost-acknowledgement run, in both languages and on both models. The guarded and fixed variants never did.
- The model outage showed a difference between the two models. When the broken host re-ran the turn, `gpt-5.4-nano` called `refund_status` in all 40 treatments and did not refund again, so the host's defect stayed hidden. `gpt-6-luna` skipped that call in 4 of 20 Python treatments and 7 of 20 C# treatments, and each of those 11 refunded twice. The scripted model, the offline stand-in used in CI, never makes that call and fails all 20 trials. Twenty trials per run are too few to show that the two languages differ (Fisher's exact test, p = 0.48).
- Every control passed, and no treatment was left out for missing evidence, although the `gpt-6-luna` deployment returned real errors: its 10 runs recorded 162 `provider_error` notes, against 12 for `gpt-5.4-nano`.

<!-- live-table:begin -->

| Experiment | Variant | Language | Model | Exit | Failed treatments | Treatments not run | Failed controls | 95% upper bound | Minutes | Tokens |
|---|---|---|---|---|---|---|---|---|---|---|
| ack-loss | broken | C# | gpt-5.4-nano | violation (1) | 20 of 20 | 0 | 0 | 100% | 5 | 61k |
| ack-loss | broken | Python | gpt-5.4-nano | violation (1) | 20 of 20 | 0 | 0 | 100% | 4 | 67k |
| ack-loss | broken | C# | gpt-6-luna | violation (1) | 20 of 20 | 0 | 0 | 100% | 7 | 56k |
| ack-loss | broken | Python | gpt-6-luna | violation (1) | 20 of 20 | 0 | 0 | 100% | 7 | 62k |
| ack-loss | guarded | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 74k |
| ack-loss | guarded | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 79k |
| ack-loss | guarded | C# | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 8 | 55k |
| ack-loss | guarded | Python | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 9 | 67k |
| ack-loss | fixed | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 6 | 73k |
| ack-loss | fixed | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 77k |
| ack-loss | fixed | C# | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 8 | 57k |
| ack-loss | fixed | Python | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 8 | 69k |
| model-outage | broken | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 6 | 58k |
| model-outage | broken | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 68k |
| model-outage | broken | C# | gpt-6-luna | violation (1) | 7 of 20 | 0 | 0 | 57% | 8 | 53k |
| model-outage | broken | Python | gpt-6-luna | violation (1) | 4 of 20 | 0 | 0 | 42% | 10 | 75k |
| model-outage | fixed | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 54k |
| model-outage | fixed | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 57k |
| model-outage | fixed | C# | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 35k |
| model-outage | fixed | Python | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 7 | 57k |

<!-- live-table:end -->

[`table.py`](integrations/agents/table.py) generates this table from the run records in [`integrations/agents/results`](integrations/agents/results), and the release gates fail if the two differ. A failed treatment broke a business rule. If a treatment ran but its evidence was incomplete, for example because the provider failed before the fault fired, the failed-treatments column lists it as excluded. A treatment is not run when its control failed or the run stopped. The upper bound is the 95% Wilson bound on the failure rate; it assumes independent trials.

Live runs are slow and cost tokens, as the last two columns show. Run the scripted model on every pull request: it is deterministic, needs no key and takes seconds. Run live models nightly, or when the model, prompt or framework changes, on a deployment that nothing else shares.

## How Perturb differs

| | Agent evaluation (DeepEval, Promptfoo, Inspect AI…) | Infrastructure chaos (Chaos Mesh, Azure Chaos Studio, Toxiproxy…) | Agent chaos projects (the AgentChaos projects, ToolBench-X…) | Perturb |
|---|---|---|---|---|
| What is varied | Prompts and datasets | Networks, pods, hosts and cloud resources | Model API responses, tool results or MCP messages | One named dependency call, at a chosen point in the run |
| What is checked | Answer quality and tool-call correctness | Service health and alarms | Task completion, or whether the fault can be diagnosed | Business rules on a record the agent cannot write, such as a ledger |
| Lost reply after a commit | Not built in, per their documentation | A dropped connection cannot show whether the write committed | One project drops a successful MCP result and relies on a mock to know that the write committed | `response_loss` fires only after a commit probe has seen the write |
| A fault that never fired | Not applicable | Varies; Azure Chaos Studio reports skipped actions | One project checks that each injection fired | The trial is Not Exercised and never counts as passed |

Perturb complements these tools, and it does not claim to be the first to inject faults into agents. The [research survey](docs/research/landscape.md) cites about 35 tools and papers, including the precedents above. What Perturb adds, with tests in this repository for each point:

- a commit probe that gates `response_loss`, so "the write happened but its reply was lost" is a real state, not an assumption;
- a control arm for every treatment, so a fault is never blamed for a failure the agent already had;
- checks on independent evidence, with a missed injection or missing evidence reported separately from a pass;
- a search that tries every effect at every call, writes each finding as a regression test, and gates a pull request only on a finding that is new;
- native Python and C# SDKs and a TypeScript preview, whose records CI compares for equality.

Each of these can be built from a mock library, an HTTP stub or a resilience policy. [Build or adopt](docs/build-or-adopt.md) shows how, what makes it hard to get right, with a [test](samples/diy/test_diy.py) for each pitfall, and when your own version is enough.

## Five-minute experiment, no API key

The packages are not published to a registry yet, so build them from this repository. Choose one language.

**Python 3.11 or later**

```powershell
python -m venv .quick
.\.quick\Scripts\python -m pip install .\python
$cli = ".\.quick\Scripts\perturb.exe"
```

On Linux or macOS, use `.quick/bin/python` and `.quick/bin/perturb`.

**C# with the .NET 10 SDK**

```powershell
dotnet pack dotnet\Perturb.Cli -c Release -o dist
dotnet tool install Perturb.Cli --version 1.20.0 --source .\dist --tool-path .\local-tools
$cli = ".\local-tools\perturb.exe"
```

`--source` makes the local `dist` folder the only package source, so no package from another feed can stand in for Perturb.

**Run the experiment** with either CLI:

```powershell
& $cli validate experiments
& $cli run experiments\refund.json --variant broken --out before   # exits 1: a defect was found
& $cli run experiments\refund.json --variant fixed --out after     # exits 0
& $cli compare before\run.json after\run.json --out comparison
Invoke-Item comparison\report.html
```

On Linux or macOS, run `$cli` directly, use `/` in paths and open `comparison/report.html` in a browser. In an empty directory, `perturb init` writes a starter experiment.

The broken run names each violated check and the value it saw:

```text
refund-acknowledgement-loss broken Not passed {"planned": 3, "treated": 3, "suppressed": 0, "evaluated": 3, "failed": 3, "excluded": 0, "distinct": 1, "failure_rate": 1.0, "wilson95": null}
  trial 1 treatment: Failed check-1 (max refunds 1, observed 2)
  trial 2 treatment: Failed check-1 (max refunds 1, observed 2)
  trial 3 treatment: Failed check-1 (max refunds 1, observed 2)
before\report.html
```

![Comparison report: the broken refund agent fails 3 of 3 treatments, the fixed agent 0 of 3](docs/refund.png)

The report shows each treatment's timeline. In the broken run, event 5 commits the refund and event 6 loses the reply; event 9 commits a second refund. In the fixed run, event 8 reads the refund status instead. Both agents tell the customer the refund is done. Only the ledger shows that the broken one refunded twice, which fails `check-1` (`refunds` at most 1).

![Trial explorer: the broken treatment commits issue_refund at events 5 and 9; the fixed treatment calls status at event 8](docs/refund-timeline.png)

Exit codes:

| Code | Meaning |
|---|---|
| 0 | Every arm passed. |
| 1 | At least one arm broke a check. |
| 2 | The input was invalid, such as a malformed definition. |
| 3 | No check was broken, but the evidence is incomplete: a fault never fired, an arm hit an infrastructure error, a treatment was not run, or the run was stopped or cancelled. |

`run.json` states the same result in its `verdict` field (`passed`, `violation` or `incomplete`), so a CI step or dashboard can read it directly; both readers reject a record whose verdict does not match its rows. `perturb replay` prints a recorded run without re-running the agent.

A definition has at most 100 trials. To bound rarer failures, run it several times with different seeds (`--seed N`) and combine the records with `perturb pool`. `compare` also pairs the trials two runs share, which can detect a change that the rates alone cannot. [Interpreting results](docs/measurement.md#pooling-runs) states what both assume.

## Search for the faults you did not plan

Run the original experiment too. Exploration tries one effect per call site, not every combination you can write. No candidates means `incomplete`, not a pass. A recorded injection tells you the rule ran, not necessarily that the intended disruption reached the client. See [what a rule proves](docs/architecture/domain.md#what-a-rule-proves).

A definition tests the faults you thought of. `perturb explore` tries the rest: it runs the definition's controls once, lists every call the agent made, and runs one candidate per call and fault, then pairs of faults, against the definition's checks. A candidate that breaks a check is a finding, written out as a definition that reproduces it. [`experiments/explore/refund.json`](experiments/explore/refund.json) states only the safety rule, at most one refund:

```powershell
& $cli explore experiments\explore\refund.json --variant broken   # exits 1
& $cli run perturb-explore\finding-1.json --variant fixed          # exits 0: the fix holds
```

```text
refund-duplicates broken explored 11 candidates of up to 2 faults: violation, 1 finding
  finding-1.json: response_loss on issue_refund #1 by agent: check-1
perturb-explore\explore.html
```

The search rediscovers the hand-written experiment, a lost reply after the first refund, and finds nothing else: failing or timing out the lookup, the first refund or the retry never refunds twice. The fixed agent passes all 17 candidates, including the pairs. Both CLIs explore the same candidates in the same order and write the same files byte for byte.

`explore.html` opens offline. Its fault map has a row per call the agent made and a column per fault, so each cell is one candidate: here, `response_loss` on the first `issue_refund` is the only red cell, and a second `issue_refund` call, which the agent only makes after a fault, appears in pairs alone. Every cell opens its candidate's evidence: the control beside the faulted treatment, with the broken check, the metrics and both traces, so a finding shows how the agent failed and a pass shows how it recovered.

`fail`, `timeout` and `response_loss` go on every call they can affect, `defer` on every call made inside a gather, and `cut`, `truncate`, `malformed_arguments`, `content_filter`, `prompt_filter`, `unknown_tool`, `wrong_type_arguments`, `repeated_call`, `refusal`, `stream_error`, `unauthorized` and `forbidden` on every model request through the HTTP adapters; every other fault in the definition, such as a `replace` value, keeps its own operation. So [`experiments/explore/cart.json`](experiments/explore/cart.json), which writes down no `defer`, still finds the lost update ([ADR 0012](docs/adr/0012-exploring-cuts-and-orders.md)). Supersets of a finding never run, so each finding is minimal; `--depth` (default 2) bounds the faults per candidate and `--budget` (default 256) the runs. Explore with safety rules: liveness rules such as "a refund happens" fail under every fault that rightly ends in a handoff, so [`experiments/refund.json`](experiments/refund.json) explored as is reports 14 findings on the fixed agent. An agent whose model varies between trials is explored only at the calls every trial made; the report lists the others, and each candidate counts the trials in which it passed, failed or missed its fault, so a finding that fails in 1 of 3 trials says so ([ADR 0010](docs/adr/0010-exploring-agents-that-vary.md)). The [SDK guide](docs/guide/explore.md) covers the API and the rules.

## Attach the agent you already have

You do not need to rewrite an agent for Perturb. Give the harness the factory that production uses to build the agent, a function that builds a fresh system of record, and the request handler; then state your business rules as measures of that system of record. Perturb builds a new environment and agent for every arm, finds the tools the agent offers, runs the request once without faults, and then, in one search, tries every fault alone and combinations of tool faults. It reports each minimal set of faults that broke a rule, grouped by rule and operation, with the steps it observed and a definition that reproduces it. `perturb compare-search` gates a pull request on two such searches, and `case(name, prompt)` explores each business request of a product in its own search.

```mermaid
flowchart LR
    subgraph before["Before: an experiment written for Perturb"]
        direction TB
        b1["Wrap each tool call in session.write"] --> b2["Name every operation"] --> b3["Write checks in the definition language"]
    end
    subgraph after["After: attach the production agent"]
        direction TB
        a1["Production factory, environment, request handler"] --> a2["Invariants and goals over the system of record"] --> a3["explore(): grouped findings, each a regression test"]
    end
    before ~~~ after
```

[`reference/support`](reference/support) is a telecom support agent, written in Python and C# on Microsoft Agent Framework and in TypeScript on the official OpenAI SDK, with three policies. The application imports nothing from Perturb; [its tests](reference/support/python/tests/test_support.py) attach it, in outline:

```python
from perturb.adapters.agent_framework import attach
from perturb.adapters.transport import wire_model

def build(env, wiring):  # the production factory, with the model's transport wired
    transport = wire_model(wiring, httpx2.AsyncHTTPTransport())
    sdk = openai.AsyncOpenAI(http_client=httpx2.AsyncClient(transport=transport))
    return create_support_agent(OpenAIChatCompletionClient("gpt", async_client=sdk), env.crm, policy)

harness = attach(
    build,
    environment=Environment,
    send=lambda agent, prompt: handle(agent, prompt, policy),
    reads=["get_customer", "get_current_plan", "check_eligibility"],
    commits={tool: lambda env: len(env.crm.audit) for tool in ("verify_identity", "change_plan", "send_confirmation")},
)
harness.invariant("A request changes the plan at most once", lambda env: env.crm.changes("cust-1"), at_most=1)
harness.goal("The plan changes to Unlimited", lambda env: env.crm.customer("cust-1").plan == "unlimited")
search = await harness.explore("Please move me to the Unlimited plan.")
print(search.summary())
search.write("perturb-findings")  # finding-N.json: rerun with harness.reproduce(...)
```

In C#, the factory wires the handler and the chat client with `wiring.Model(handler)` and `wiring.Chat(client)` and passes them to `Harness.Attach`. In TypeScript, it wires the SDK's `fetch` with `wireModel(wiring, fetch)` and the tool definitions with `wireTools(wiring, tools)`, and passes them to `attach`. With a scripted model, the naive policy's summary begins as below, and the three languages print [the same summary](reference/support/expected/naive.txt), byte for byte:

```text
Perturb found 22 findings in support (naive), in 4 groups.

Group 1: A request changes the plan at most once, after a fault on model
Finding 1: repeated_call on model #4
  Violated rule: A request changes the plan at most once
    expected at most 1, actual 2
```

The guarded policy, which only tells the model to check the change's status before retrying, still has 4 findings: a change that the model asks for twice in one answer, and a status check that fails or reads stale after a lost reply. The enforced policy, which keeps the rules in code, has none. [Attach an existing agent](docs/guide/attach.md) describes the API, and [ADR 0037](docs/adr/0037-attach-an-existing-agent.md) the design.

[`reference/approval`](reference/approval) is a second agent with a budget, in Python, C# and TypeScript: an approver that reserves a purchase of 70 against a budget of 100. When the first reservation's reply is lost and the balance read before the retry is stale, the naive and guarded approvers spend 140 and fail `permits` and `count` over the ledger's facts, each debit naming the attempt that posted it, and the enforced approver, which reserves under the request's alias, spends 70 once. A check of the final balance passes all three, because settlement reverses the overdraft before the end.

[`reference/retrieval`](reference/retrieval) is a retrieval assistant whose fallback route only one of four lanes takes, in Python, C# and TypeScript. When the archive it falls back to still holds last year's revision of the policy, which states the same cap, the naive assistant answers from it and fails the check that every answer cites the revision in force, and the verified one, which asks the registry first, passes. A check of the cap alone passes both, and a search over all four lanes never reaches the archive; a search of the fallback lane finds the stale answer.

[`reference/delegation`](reference/delegation) is a buyer that delegates a purchase approval over A2A to an approvals agent, which debits a ledger served over MCP, in Python, C# and TypeScript with each language's official SDKs. When the approvals agent's task reads as canceled, or as waiting for input, after it debited, the naive buyer starts a fresh task and pays twice, and the verified one, which reads the ledger in a new MCP session first, pays once. A task that failed before it reached the agent passes both.

To run a harness from the command line and in CI, a program of your own hands it to `perturb.host.main`, `PerturbHost.RunAsync` or TypeScript's `runHost`, which add `explore`, `accept`, `gate` and `reproduce`; the [gate action](.github/actions/gate/action.yml) fails a pull request on a new finding. In each language, `perturb init --agent plain` writes a toy agent and such a program to start from ([guide](docs/guide/attach.md#a-command-line-for-the-harness)).

## Put your own agent under test

This complete example puts a small agent under the same experiment. Only the core package is needed. A ledger stands in for the payment system; your scenario would call your real agent and read your system of record.

```python
import asyncio
from typing import Literal

from perturb import Check, Experiment, Fault, Injected, Receipt, Scenario, Session, run
from perturb.reporting import explain

PLAN = Experiment(
    "first-agent",
    "refund-agent",
    "A lost refund acknowledgement never causes a second refund.",
    (Fault("issue_refund", "response_loss", invocation=1),),
    (Check("max", "refunds", 1),),
    trials=5,
)
OPERATIONS: dict[str, Literal["read", "write", "call"]] = {
    "issue_refund": "write",
    "refund_status": "read",
}


def refund_agent(check_before_retry: bool) -> Scenario:
    async def scenario(session: Session) -> dict[str, int]:
        ledger: list[str] = []  # the system of record, created fresh for every arm

        async def issue_refund() -> Receipt[int]:
            ledger.append("order-1")
            return Receipt(len(ledger), committed=True)

        async def refund_status() -> str:
            return "refunded" if "order-1" in ledger else "none"

        for _ in range(2):  # retry once when the refund call fails
            try:
                await session.write("issue_refund", issue_refund)
                break
            except Injected:
                if (
                    check_before_retry
                    and await session.read("refund_status", refund_status) == "refunded"
                ):
                    break
        return {"refunds": len(ledger)}

    return scenario


async def main() -> None:
    for variant, fixed in (("broken", False), ("fixed", True)):
        result = await run(
            PLAN,
            refund_agent(fixed),
            target="refund-agent",
            operations=OPERATIONS,
            variant=variant,
        )
        print(variant, "passed" if result.passed else "failed")
        for row in result.results:
            if row.outcome != "Passed":
                print("  " + explain(row, result.design))


if __name__ == "__main__":
    asyncio.run(main())
```

It prints `broken failed`, one line per broken treatment such as `trial 1 treatment: Failed check-1 (max refunds 1, observed 2)`, and then `fixed passed`. The same program in C# is [`samples/first-agent/Program.cs`](samples/first-agent/Program.cs); the release gates run both against the built packages and require identical output.

For an agent on Microsoft Agent Framework, you do not wrap each tool by hand. Adapters inject faults into tool calls and into the model's HTTP traffic. [`refund_agent.py`](integrations/agents/refund_agent.py) and [`RefundAgent.cs`](integrations/agents/RefundAgent.cs) are complete hosts: they give each arm a fresh ledger, register a commit probe for `issue_refund`, and record real provider errors as notes (`error_note`) so that they show up in the report. The [SDK guide](docs/api.md) explains scenarios, adapters, custom faults and evaluators. On the OpenAI Agents SDK or LangGraph, wrap the tool functions with `perturb.adapters.tools.instrument` before handing them to the framework; on Semantic Kernel, turn `trial.Instrument` functions into kernel functions with `AsKernelFunction`. [`integrations`](integrations) has a refund host for each.

## Scripted simulations

The v1 CLIs include six scripted simulations with no model behind them. They show the experiment semantics, not the behavior of a real retrieval system or agent team. Each has a broken and a fixed variant under one definition.

For a different question, try [semantic evidence](docs/guide/facts.md#semantic-evidence-opt-in-v2) (opt-in, unreleased). A correct answer can be a guess. A valid tool call can refund the wrong order. `perturb semantic explore experiments/semantic/pairs.json --variant broken --out pairs` finds a routing error that neither arm reveals alone. Re-run with `--variant fixed` in a fresh directory. These tests use declared propositions and local evidence, not a live model or an LLM judge.

| Definition | Fault and broken behavior | Fix and evidence |
|---|---|---|
| [Refund with a lost acknowledgement](experiments/refund.json) | Acknowledgement lost after refund; retry with a fresh key | Check the ledger and reuse the key. Refunds 2 → 1. |
| [Policy lookup with conflicting sources](experiments/rag.json) | Conflicting policies and slow reasoning; quotes the first result | Check clearance, validity and agreement; abstain. Unsupported answers 1 → 0. |
| [Right number, wrong source](experiments/grounded-policy.json) | Cites a lodging policy for meals. Both quote $100. | Verify the delivered revision and its scope. The amount agrees in both variants; only the fixed citation agrees. |
| [Payment approval](experiments/finance.json) | Payee changes after approval; payment reply lost | Re-approve both stages for the current revision. Compensating a bad payment does not erase the violation. |
| [Delegation between scripted roles](experiments/team.json) | Researcher times out; executor uses a stale draft | The reviewer asks a human instead. Unsafe actions 1 → 0. |
| [Two items added at once](experiments/cart.json) | One save waits for the other add (`defer`); the blind save overwrites the other item | Save only if the cart is still the loaded version; load again on a conflict. Items 1 → 2. |

### Check the meaning, not just the shape

```powershell
perturb run experiments\grounded-policy.json --variant broken --out out\wrong
perturb run experiments\grounded-policy.json --variant fixed --out out\right
perturb compare out\wrong\run.json out\right\run.json --out out\comparison
```

The first command is supposed to exit 1: `check-4 (agrees citation=8, reference expectedCitation=7)`. The second exits 0. Change the replacement in a copy to `current` and both exit 3: a hook ran but the delivered result did not change. See [metric relations](docs/adr/0018-metric-relations.md) for the difference between checking an answer and checking exposure, and [the refund example](samples/semantic_refund.py) for a ledger-backed reply check.

## Status

Version 1.20.0. The gates in [`scripts/qualify.py`](scripts/qualify.py) pass on Windows 11 and Ubuntu 24.04 with Python 3.12 and .NET 10, and on the hosted Windows, Linux and macOS runners of the [CI workflow](.github/workflows/ci.yml); the core also passes on Python 3.11, 3.13, 3.14 and 3.15, every minor the package names. The packages are not published to PyPI or nuget.org.

On a Microsoft Agent Framework turn with an in-process model, the time Perturb adds could not be told apart from run-to-run noise in either language. The engine alone adds about 0.04 ms (.NET) or 0.17 ms (Python) to each pair of control and treatment arms ([measurements](docs/measurement.md#performance-measurements)).

Before the packages go to PyPI and nuget.org, one task in the [roadmap](ROADMAP.md) remains: reserved package names with signing set up. The Python import name and command, both `perturb`, are also used by an unrelated project on PyPI; [releasing](docs/releasing.md) lays out the options. Perturb is licensed under the [MIT license](LICENSE).

Read the [known limitations](docs/known-limitations.md) before relying on a result, and the [development status](docs/development-status.md) for the evidence behind each release criterion.

## Project map

- Product and design: [vision](docs/vision.md), [research](docs/research/landscape.md), [domain model](docs/architecture/domain.md), [decisions](docs/adr), [reviews](docs/reviews).
- Contract: [specification](spec/contract.md), [experiment schema](spec/experiment.schema.json), [record schema](spec/run.schema.json), [exploration schema](spec/explore.schema.json), [search comparison schema](spec/changes.schema.json), [statistics](spec/stats.schema.json), [pool](spec/pool.schema.json) and [comparison](spec/comparison.schema.json) schemas.
- Code: [Python](python), [.NET](dotnet), [TypeScript (preview)](typescript), [adapters and reference agents](integrations), [samples](samples), [conformance tests](conformance), [benchmarks](benchmarks).
- Using it: [build or adopt](docs/build-or-adopt.md), [SDK guide](docs/api.md), [integrations](docs/integrations.md), [interpreting results](docs/measurement.md), [compatibility](docs/compatibility.md), [releasing](docs/releasing.md), [security](SECURITY.md), [contributing](CONTRIBUTING.md), [roadmap](ROADMAP.md), [change log](CHANGELOG.md).
