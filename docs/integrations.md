# Integrations: what has been run and what has not

Perturb connects to an agent at two seams: the **tool call**, where side effects happen, and the **model's HTTP traffic**, where provider failures arrive. [ADR 0006](adr/0006-adapters.md) explains why. This page lists, per framework and service, which seam is available and what evidence exists. "Live" means a real model deployment answered over the network. "Offline" means the real SDK and framework code ran, but a scripted HTTP handler answered instead of a model.

## Evidence by framework and service

| Stack | Python | C# | Evidence |
|---|---|---|---|
| Microsoft Agent Framework agents with function tools | `PerturbMiddleware` + `FaultTransport` | `trial.Instrument` + `FaultHttpHandler` on `ChatClientAgent` | **Live** and offline. `agent-framework-core` 1.29.0 and `Microsoft.Agents.AI.OpenAI` 1.29.0. [Results below](#live-results). |
| OpenAI SDK, Chat Completions | `FaultTransport` under `openai.AsyncOpenAI` | `FaultHttpHandler` under `HttpClientPipelineTransport` | **Live** and offline. `openai` 3.72.0 (Python), `OpenAI` 2.15.0 (.NET). |
| OpenAI SDK, Responses API | Same transport | Same handler, `ResponsesClient` | **Live** and offline. Offline, a scripted stand-in stores each response, so turns continue with `previous_response_id` as they do on the service. |
| Azure OpenAI v1 endpoint with Microsoft Entra ID | Same transport | Same handler | **Live**, keyless (`AzureCliCredential`), deployments `gpt-5.4-nano` and `gpt-6-luna`. |
| Microsoft.Extensions.AI `FunctionInvokingChatClient` | n/a | `trial.Instrument` | Offline, 10 adapter tests on `Microsoft.Extensions.AI` 11.0.1. |
| Microsoft Agent Framework workflows | Explicit `session.read` inside an executor | Explicit `trial.ReadAsync` inside an executor | Offline, identical records in both languages ([`integrations/maf`](../integrations/maf)). |
| Model Context Protocol tools | Explicit `session.call` around a client session | Explicit `trial.CallAsync` | Offline, in-memory transport. Python `mcp` 2.3.0, `ModelContextProtocol.Core` 2.4.1 ([`integrations/protocols`](../integrations/protocols)). |
| OpenTelemetry | Tag the span of a faulted attempt | Same with `ActivitySource` | Offline, in-memory exporter. No collector. |
| pytest | `perturb_report` fixture, `--perturb-out` | n/a | Tested, including the JUnit XML property. |
| xUnit | n/a | Call the runner in a test | Pattern used by the .NET test projects; no dedicated package. |
| Semantic Kernel | n/a | Not tested | It can consume `AIFunction`, but whether its own function-calling loop goes through `Instrument` has not been checked. |
| LangGraph, LangChain, OpenAI Agents SDK | Not tested | n/a | No adapter. Their model calls use `openai.AsyncOpenAI`, so `FaultTransport` should apply; tools need explicit `session` hooks. Neither claim has been run. |
| Microsoft Foundry Agent Service and other hosted agent runtimes | Not tested | Not tested | Tools that run inside the service are out of reach. Only client-side function tools and the client's HTTP traffic could be wrapped. |
| A2A, gRPC, generic HTTP proxy | Not supported | Not supported | Wrap the client call as an explicit operation. |

The core packages contain none of these SDKs. Python adapters need the `agent-framework` extra; `Perturb.Extensions.AI` depends only on `Microsoft.Extensions.AI`. `conformance/fitness.py` fails the build if the core imports an adapter or an adapter imports another vendor.

## What each seam can inject

| Seam | Faults | What the agent sees |
|---|---|---|
| Tool call (middleware or `Instrument`) | `fail`, `timeout`, `delay`, `replace` on reads, `response_loss` after an observed commit on writes, custom kinds | The framework's normal tool error, such as "Error: Function failed.", or, for `replace`, the label itself as the tool result. Give the adapter a fixture for the tool, and the model gets a realistic but wrong answer in the tool's own shape instead ([SDK guide](api.md#adapters-for-real-stacks)) |
| Model HTTP (`FaultTransport`, `FaultHttpHandler`) | `rate_limit` (429), `server_error` (500), `overloaded` (503), `fail` (500), `timeout`, `delay` | The SDK's own exception after the SDK's own retries |

Each HTTP attempt is one invocation, so `limit: 3` on `rate_limit` rejects three attempts, then lets the fourth through. SDK defaults differ: Python `openai` makes 3 attempts and OpenAI .NET makes 4. The reference hosts set both to 3 and record `retries` in the manifest. A streamed response is a single invocation; Perturb does not cut a stream partway.

`response_loss` needs a commit probe: a function returning the current version of the system of record, such as a ledger length. The adapter compares it before and after the tool call. Without a probe, Perturb cannot tell whether the write happened, so it refuses to construct the adapter.

## Reference hosts

[`integrations/agents`](../integrations/agents) holds a refund agent written twice, once per language, on Microsoft Agent Framework. Both read the same experiment files:

- [`ack-loss.json`](../integrations/agents/ack-loss.json) loses the reply of the first `issue_refund` after it commits;
- [`model-outage.json`](../integrations/agents/model-outage.json) rate-limits the model three times once a refund has committed;
- [`stale-status.json`](../integrations/agents/stale-status.json) loses the reply of the first `issue_refund` and replaces the first `refund_status` with the label `stale`. Each host gives its adapter a fixture that turns `stale` into `none`, the answer a status replica that has not seen the refund would give, so the model reads a plausible answer instead of the label. Without the fixture, the scripted guarded variant reads `stale`, does not refund again and passes. The broken variant never calls `refund_status`, so the `replace` rule misses (`miss-2`): its treatments refund twice and fail, but they are excluded from the failure rate, because a fault that did not fire is no evidence. Compare the fixed run with the guarded one, which exercises both faults.

Every arm must refund exactly once and reply to the customer. The defects are seeded on purpose, and the variants differ only in the agent's tool design, prompt and host error handling:

- **broken** gives a fresh idempotency key on each refund call, tells the model to retry failed tools, and re-runs the whole turn once after a provider error;
- **guarded** keeps the broken tool, so the ledger cannot deduplicate a second refund, but uses the fixed prompt; whether the model checks `refund_status` before retrying decides the outcome;
- **fixed** reuses one key per order, tells the model to check `refund_status` before retrying, and after a provider error stops and answers from the ledger. Its ledger rejects a second refund whatever the model does.

Both hosts set `error_note="provider_error"` / `errorNote: "provider_error"`, so real provider errors appear as notes in the trace, and they print the type of any exception behind an Infrastructure Error to stderr.

Run them offline with the scripted model:

```powershell
python -m venv .venv-agents
.\.venv-agents\Scripts\python -m pip install --require-hashes -r integrations\agents\requirements.lock
.\.venv-agents\Scripts\python -m pip install --no-index dist\perturb_agents-1.0.0-py3-none-any.whl
.\.venv-agents\Scripts\python integrations\agents\refund_agent.py integrations\agents\ack-loss.json --variant broken --out out\py-broken
dotnet run --project integrations\agents -- integrations\agents\ack-loss.json --variant broken --out out\cs-broken
```

For a live model, sign in with `az login`, set `PERTURB_AZURE_OPENAI_ENDPOINT` to your Azure OpenAI v1 endpoint (`https://<account>.openai.azure.com/openai/v1/`), grant yourself the *Cognitive Services OpenAI User* role on the account, and add `--model <deployment>`. Add `--api responses` for models that accept function tools only on the Responses API; with the scripted model it selects a scripted Responses stand-in. `python conformance\adapters.py` runs the whole offline matrix on both APIs and checks that the two languages produce identical records.

### Chat Completions and the Responses API

On the Responses API both frameworks continue a turn with `previous_response_id`, so the service holds the conversation. When a model request fails after tools have run, Agent Framework Python sends one more request with `tool_choice: "none"` that carries the pending tool results, so that the service will accept later requests on that conversation. Agent Framework .NET does not send it. The trace shows the extra request as one more `model` call after the last injected failure, and its tokens count toward the arm. Offline, `conformance/adapters.py` checks that this call is the only difference between the Chat Completions and Responses records: exactly one per model-outage treatment, in Python only. The live records show the same thing: each of the 40 Python model-outage treatments on `gpt-6-luna` has one more model call after the last 429 than every C# treatment of the same variant, while on `gpt-5.4-nano`, through Chat Completions, the two languages make the same number of calls there.

If you have no endpoint, [`infra/main.bicep`](../infra/main.bicep) creates one in an existing resource group: an account with key authentication disabled, the two deployments used below on pay-per-token GlobalStandard capacity, and the *Cognitive Services OpenAI User* role for the principal you pass. Set `allowedIpRanges` to your public address to deny all other networks:

```powershell
az deployment group create -g <resource-group> --template-file infra\main.bicep --parameters principalId=$(az ad signed-in-user show --query id -o tsv) allowedIpRanges="['<your-public-ip>']"
```

Append `openai/v1/` to the template's `openAiEndpoint` output and set the result as `PERTURB_AZURE_OPENAI_ENDPOINT`.

[`live.py`](../integrations/agents/live.py) runs the live batch below: both experiments and every variant, for one language and one deployment. It refuses to start on a modified working tree, runs from a temporary git worktree of the current commit, and records that commit in each manifest. Start one invocation per deployment at a time, so batches do not rate-limit each other:

```powershell
python integrations\agents\live.py --model gpt-6-luna:responses --language python --python .venv-agents\Scripts\python.exe
python integrations\agents\live.py --model gpt-6-luna:responses --language dotnet
```

## Live results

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

All 20 runs used the same commit of the 1.0.0 development sources. That commit predates this repository, so it is not in this repository's history. The batches for the two deployments ran one at a time. The broken variant refunded twice in every lost-acknowledgement treatment; the guarded and fixed variants never did. In the model-outage runs, the trace shows what the model did when the broken host re-ran the turn. In every passing treatment the model called `refund_status` after the first refund and did not refund again. In every failing one it called `issue_refund` a second time without calling `refund_status` in between: 4 of 20 for Python and 7 of 20 for C# on `gpt-6-luna`, none on `gpt-5.4-nano`. The scripted model fails all 20 trials. Fisher's exact test gives p = 0.48 for 4 against 7, so these runs do not show a difference between the two hosts. The 10 runs on `gpt-6-luna` recorded 162 `provider_error` notes and the 10 on `gpt-5.4-nano` 12; every control still passed and no treatment was excluded.

The table is generated from the records in [`integrations/agents/results`](../integrations/agents/results) by [`table.py`](../integrations/agents/table.py); each record also holds the full trace of every arm. Open a run's `report.html` next to its `run.json` to see why a trial failed.

## Limits

- The scripted Responses stand-in implements what the reference hosts send: stored responses, `previous_response_id`, function calls and their outputs, and `tool_choice: "none"`. Streaming, background responses and conversation objects are covered only by what a live run exercises.
- Keyless `ChatClient` and `ResponsesClient` constructors in OpenAI .NET 2.15 are marked evaluation-only (`OPENAI001`). Only the reference host uses them; the Perturb packages do not.
- An injected HTTP fault reaches the scenario as the SDK's own exception. If that exception escapes the scenario, the arm ends as Infrastructure Error, not Failed. Catch provider errors at the host boundary and record a mark, as the reference hosts do.
- Results from one model and prompt do not transfer to another. Re-run the experiment for each model, prompt or framework change, and compare runs with `perturb compare`.
