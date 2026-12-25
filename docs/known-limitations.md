# Known limitations of 1.0.0

Perturb tells you how an agent behaved under faults you chose, in an environment you control. The limits below say where that evidence stops. Read them before using a result to approve a release.

## What a result can and cannot show

| Area | Limit | What to do |
|---|---|---|
| Sample size | 20 trials with 0 failures bound the failure rate only to at most 16.1% (95% Wilson). A run has at most 100 trials, and 0 failures in 100 bound it to 3.7%. `perturb pool` combines runs, but the combined interval holds only if the runs are independent samples of one system, which the records cannot show: shared state, provider drift between runs, or pooling until the interval looks good all break it. | Choose `trials` from the failure rate you must rule out, and read the interval in the report, not just the verdict. Fix the number of runs in advance, give each its own seed and pool only runs from one window ([pooling runs](measurement.md#pooling-runs)). |
| Model behavior | A verdict holds for one model deployment, prompt, tool set and framework version. In live testing, the reference broken host re-runs the whole turn after a model outage, and whether that refunds twice depended on the model. `gpt-5.4-nano` called `refund_status` in all 40 trials and did not refund again, so the defect stayed hidden. `gpt-6-luna` skipped that call and refunded twice in 11 of 40. The scripted model exposed the defect in every trial. | Record these in the manifest, re-run on every change, and keep a scripted model as a regression baseline for defects a live model may not trigger. |
| Real provider errors | The environment fails too. In an earlier live run, two batches shared one deployment and drew 164 real 429 responses (counted by Azure Monitor, not by Perturb). They made two control arms fail, one by reproducing the double refund without any injection, and kept one fixed treatment from refunding at all. In the batch reported in the README, which ran one batch per deployment at a time, the `gpt-6-luna` deployment still returned errors that produced 162 `provider_error` notes over 10 runs; every control passed. Perturb records only what passes through its adapters: real errors appear in the trace only when the HTTP adapter's `error_note` / `errorNote` is set. In .NET a cancellation, including the `HttpClient` timeout, is not noted, because the handler cannot tell it from the caller's own cancellation; Python notes httpx timeouts. | Set `error_note` / `errorNote`. Give the deployment headroom or run one batch per deployment at a time. A failed control already keeps its trial out of the fault's statistics, but a real error during a treatment counts against the agent. |
| Escaped exceptions | An uncaught `Injected` from a tool hook ends the arm as Failed (`unhandled`). An injected HTTP fault, however, reaches the scenario as the SDK's own exception, such as `RateLimitError`. If that escapes, the arm ends as Infrastructure Error, because Perturb cannot tell it from a crash in the harness. The same holds for errors outside the model call, such as a failed Microsoft Entra token refresh. An Infrastructure Error also ends the run, so later trials do not run. | Catch provider errors at the host boundary and record a mark, as the reference hosts do. |
| Diagnosing errors | Records never contain exception text, because it can contain customer data. The exception is available only in the process that ran the experiment, as `Trial.error` / `Result.Error`, and in `assert_passed` / `AssertPassed` messages. The CLI prints the outcome, not the cause. | Log the exception type from your host, as the reference agents do on stderr, or run the failing trial again under a debugger. |
| Replaced values | `replace` substitutes a label of at most 64 characters, such as `stale`. Without a fixture, the Agent Framework and Microsoft.Extensions.AI tool adapters pass the label to the model as the tool result, so a live model sees the word, not a realistic but wrong record. | Give the adapter a fixture for the tool (Python `PerturbMiddleware(fixtures=...)`, C# `trial.Instrument(tools, commits, fixtures)`) that turns the label into the tool's own kind of answer; without an adapter, use `session.read(name, fn, replacement=...)` or `trial.ReadAsync(name, read, replacement)`. A custom fault that changes simulator state also works. |
| Commits | `response_loss` needs a commit probe that truly reflects the system of record. A probe that lies produces a wrong verdict. Nothing else may change the probed value during the call, or an unrelated change looks like a commit. Perturb never infers a commit from a network acknowledgement. | Use a ledger count, row version or similar value the agent cannot change except through the tool, in state that only the arm uses. |
| What checks measure | A check sees only the metric or event it names. The reference agents' checks count refunds in the ledger and require a `replied` mark; they do not judge whether the reply told the customer the truth, or whether the agent should have asked a human. | Add a check for every obligation a release decision rests on, such as a handoff mark, or an evaluator that reads the reply. |
| Replay | `perturb replay` re-reads a record; it does not re-run the agent. It cannot reproduce model output, so it cannot confirm a fix. | Re-run the experiment for a release decision. |
| Statistics | Intervals assume independent trials. Shared caches, rate limits or conversation state across trials break that assumption, and a varied trace does not show that it holds. The failure rate counts only evaluable treatments: a failed control skips its treatment, and a treatment the fault never reached, or that ended without evidence, is excluded. A lower rate after a change can therefore hide lost trials. Comparisons need identical definitions. The paired analysis in `comparison.json` assumes independent pairs, and it says more than the unpaired interval only when trial `i` runs the same task on both sides. | Isolate state per arm, compare only runs of the same definition, and read the planned, suppressed and excluded counts and the `attrition` warning next to the rate. |

## Execution model

| Area | Limit | What to do |
|---|---|---|
| Isolation | A scenario is ordinary host code. It can use real credentials, write outside the arm or ignore cancellation. Perturb is not a sandbox. | Run against simulators or disposable test environments with no production credentials and restricted network access. |
| Concurrency | One arm runs one operation at a time, which can hide races between parallel tool calls. | Test races with service-side fault tools or separate runs. |
| Stops and deadlines | Stopping is cooperative. A stop file or the first Ctrl+C takes effect before the next operation, so an operation that is already running finishes first. At the deadline Perturb cancels the arm, waits one second, then abandons work that is still running. Abandoned threads keep running until they finish. A second Ctrl+C cancels at once and writes no record. | Pass cancellation tokens through, and run CI jobs with their own timeout. |
| Streaming | A streamed model response is one invocation. Perturb cannot cut a stream partway. | Inject `timeout` or `delay` at the HTTP seam instead. |
| Scale | A definition has at most 100 trials, 16 faults and 32 checks. An arm has at most 256 operations, 256 child tasks, 256 metrics and about 2,048 events. Readers reject definitions over 64 KiB and records over 96 MiB; the largest record a run can produce is 75.7 MiB. Readers and reports load the whole record into memory: on the development machine, reading that record took 0.4 GB in Python and 0.3 GB in .NET, and its 79 MB report took an 86 MiB JavaScript heap in Chromium ([the largest record](measurement.md#the-largest-record)). | Split large experiments; keep batches small. To bound rarer failures, pool runs rather than lengthening them. |

## Integrations

| Area | Limit |
|---|---|
| Frameworks | Adapters exist for Microsoft Agent Framework (both languages), Microsoft.Extensions.AI (.NET) and async tool functions (`perturb.adapters.tools`). The OpenAI Agents SDK, LangGraph, Semantic Kernel and Microsoft Foundry prompt agents are tested offline only, with a scripted model; no live run has used them. LangChain agents outside LangGraph, Foundry hosted (container) agents, other hosted agent runtimes and Foundry from C# are untested. Tool error texts differ between frameworks, and a live model may react differently to each. See [integrations](integrations.md#other-frameworks). |
| Hosted agents | On a hosted agent service, Perturb reaches only the client side: function tools that the client runs and the client's HTTP traffic. Tools that run inside the service and the service's own model calls are out of reach ([integrations](integrations.md#microsoft-foundry-agent-service)). |
| Responses API | Covered offline by a scripted stand-in that stores responses and follows `previous_response_id`, and live by the 1.0.0 batch. Streaming, background responses and conversation objects are not covered offline. On this API Agent Framework Python makes one more model call than .NET after a failed model request; see [integrations](integrations.md#chat-completions-and-the-responses-api). |
| OpenAI .NET | The keyless `ChatClient` and `ResponsesClient` constructors used by the reference host are marked evaluation-only (`OPENAI001`) in OpenAI 2.15. The Perturb packages do not use them. |
| Protocols | MCP was tested in memory only. No Streamable HTTP, A2A, gRPC or proxy support. |
| Telemetry | Perturb does not export OpenTelemetry. The OpenTelemetry integration test shows only that a host can tag its own spans with the injected fault. |

## Data and operations

| Area | Limit | What to do |
|---|---|---|
| Sensitive data | Records hold labels, metrics and manifest values verbatim. There is no encryption, access control or automatic deletion. | Keep labels free of personal data and secrets, and store records as restricted test evidence. See [SECURITY.md](../SECURITY.md). |
| Custom code | Custom faults, evaluators and scenarios cannot be expressed in JSON, so the CLIs cannot run them. | Run them through the SDKs. |

## Distribution

| Area | Limit |
|---|---|
| CI | The gates have run on Windows 11 and Ubuntu 24.04 (WSL2), and on the hosted Windows, Linux and macOS runners. Pull requests run Windows and Linux only; macOS runs on every push to `main`. |
| Publication | Packages are built and verified locally. They are not signed and not published to PyPI or nuget.org. |
| Names | The Python import name and command, both `perturb`, are also used by an unrelated project on PyPI; installing both in one environment overwrites one with the other. Names must be chosen and reserved before publication ([roadmap](../ROADMAP.md)). |

## Counterexample kept on purpose

In the finance example, a payment attempt times out before dispatch and a false `paid` status follows. The corrected agent checks the journal, does not announce payment and hands off to a human. The experiment still reports **Failed**, because the required settlement did not happen. A safe response can still miss a completion requirement, and Perturb reports both facts. [`conformance/compare.py`](../conformance/compare.py) keeps this case.
