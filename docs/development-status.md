# Development status — 2026-12-26

**Version 1.0.0, with the work of roadmap 1.1 to 1.11 under Unreleased in the [change log](../CHANGELOG.md); not published to PyPI or nuget.org.** The initial release passed the [qualification matrix](#verification); the latest changes have not been verified on hosted runners. Live acceptance is still open for [1.1.3 and 1.1.4](reviews/1.1.0.md#live-acceptance-check-2026-12-26). Publication also needs reserved package names and signing. The Python import name and command, both `perturb`, are also used by an unrelated project on PyPI.

## Fault model reassessment

The [review](reviews/1.9.0.md#fault-model-review) distinguishes fault placement, exposure, independent evidence and search coverage. The v1 model supports instrumented interactions, not arbitrary failure histories. Both SDKs now verify built-in terminal sequences and refuse to pass empty searches or attribute an unhandled signal to an unexercised combination. A local 161-case differential probe found matching results, including 19 of 134 ordered pairs that still cannot be verified in v1 because custom handler returns are not recorded; `perturb.dev/v3alpha1` records them and verifies all 134 ([`conformance/fault-pairs.json`](../conformance/fault-pairs.json)). HTTP effects may mask one another; same-name deferred writes can remain ambiguous. [Next acceptance tests](../ROADMAP.md#fault-model-next-acceptance-tests) begin with per-effect evidence.

Local Windows checks for this review: 112 selected Python core tests, 199 .NET core tests, 38 selected Python and 10 selected .NET adapter tests, Ruff, mypy, .NET formatting, `conformance/fitness.py` and `conformance/compare.py` (fresh output). The [review log](reviews/1.9.0.md#fault-model-review) lists commands and SDK paths. These checks are not a new release qualification or live run.

## Definition of Done

| Criterion | Evidence | Gaps |
|---|---|---|
| A language-neutral experiment contract, domain model and runtime semantics are documented. | The [contract](../spec/contract.md) defines how calls are counted (including retries), the order in which faults apply, state under concurrency, timeout versus cancellation, the start and end of a run, evaluator errors and missing evidence. Three JSON Schemas, the [domain model](architecture/domain.md) and [ADRs](adr) record the design and why it was chosen. | [Evidence limits](architecture/domain.md#what-a-rule-proves) include effect composition and attribution. |
| Multiple faults, state- and event-dependent injection, business and temporal rules, and isolation between experiments are verified. | Faults combine operation, agent, mark, invocation, call window, chance and limit without one class per combination ([composition examples](architecture/domain.md#composition-examples)). Checks cover metric limits, required events, ordering with reset, and bounded response (`within`). Tests in both languages cover entry snapshots, rule order, concurrent independent runs, managed children and cancellation. | One arm runs one operation at a time; a gather orders concurrent work deterministically and `defer` reorders it, but work outside a gather goes in arrival order ([known limitations](known-limitations.md)). |
| Python and C# both provide the main features with natural APIs, shared definitions, conformance tests and a real agent framework. | Both SDKs, both CLIs and the reference agents read the same definition files. [`conformance/compare.py`](../conformance/compare.py) requires identical records, dry-run plans and explanations from the two languages. Microsoft Agent Framework agents in both languages ran live against Azure OpenAI ([results](integrations.md#live-results)). | LangGraph, the OpenAI Agents SDK, Semantic Kernel and Microsoft Foundry prompt agents are tested offline only; LangChain agents outside LangGraph and other hosted agent runtimes are untested ([integrations](integrations.md#other-frameworks)). |
| The abstractions were reviewed, adding a fault or an adapter was demonstrated, design rules are checked automatically, and decisions are in ADRs. | Five independent reviews and an outside developer's exercise, with a disposition for every finding ([1.0.0 reviews](reviews/1.0.0.md)). The outside developer added a fault, an adapter and an evaluator in both languages without changing Perturb. [`conformance/fitness.py`](../conformance/fitness.py) fails the build on a vendor import in a core, a dependency between adapters, an undeclared subpackage, or an unreviewed change to the public API snapshot. | Dynamic imports and reflection are outside the static checks. |
| Baseline comparison, repeated trials, statistics, proof that a fault fired, tracing, comparison, an account of reproducibility, and regression detection in CI. | Each trial pairs a control with a treatment. A fault that never fired gives Not Exercised, never Passed. `compare` reports the change in failure rate with Wilson and Newcombe intervals, adds a paired interval and an exact McNemar test over the trials both runs share, and warns about attrition. `pool` combines runs of one definition with different seeds, so more than 100 trials can bound a rare failure. Exit codes 1 and 3 separate a broken check from incomplete evidence, so CI can gate on either. [Interpreting results](measurement.md) states what is reproducible: the definition and the schedule exactly; a live model's behavior not at all. | A pooled or paired interval is only as good as its independence assumptions, which the records cannot show ([pooling runs](measurement.md#pooling-runs)). |
| All CI checks pass, the main APIs have tests and documentation, and business examples show a defect found and fixed. | `python scripts/qualify.py` passed on both systems on the sources of this repository's first commit, and on the hosted Windows, Linux and macOS runners; see [Verification](#verification). Five scripted simulations and the live refund agent each have a broken and a fixed variant under one definition. | Hosted run 51870547786 on `e67c79d` did not start its jobs because of a billing or spending-limit restriction. |
| Performance was measured, serious known defects are fixed, and limits are stated. | [Performance measurements](measurement.md#performance-measurements) cover the four modes in both languages and adapter cost on a real Agent Framework turn. Two .NET defects found while measuring are fixed: every arm made an unneeded thread-pool hop, and serialization failed when an app turns off reflection-based JSON, as Native AOT apps do. Every qualification run holds both SDKs to memory, latency and leak budgets for 40 s and round-trips the largest record a run can produce between them. [Known limitations](known-limitations.md) lists what a result cannot show. No open P0 or P1 finding remains without a disposition. | The two-hour soak ran once, on one shared Windows workstation, before the cart definition was added ([long runs](measurement.md#long-runs)). |
| Packages for both languages are built and installed in a clean environment. | The gates build a wheel and three NuGet packages, then install each into an empty environment with only the local `dist` folder as the package source and run a full experiment and the samples from it ([`conformance/install.py`](../conformance/install.py)). | Packages are not signed. |
| The README alone gets a new user to a first experiment in five minutes without an API key, and the report shows why it failed. | Following the README from a fresh clone took 35.4 s with Python and 8.7 s with C# on the test machine, with package caches warm. The CLI names the broken check and the observed value; the report's timeline shows the second commit. | Timings exclude installing Python or the .NET SDK. |
| A third party can write their own fault, adapter and evaluator from the documents. | The outside developer did so in both languages using only the documents and the built packages; their suggestions are dispositioned in the [reviews](reviews/1.0.0.md#outside-developer). | One exercise, by an agent rather than a human team. |

## Verification

On 2026-12-26 after resolving all 18 issues (#5–#22) from the [dual-model full-repository audit](reviews/1.9.0.md#dual-model-audit-2026-12-26), the sources passed every gate of `python scripts/qualify.py` in a fresh Windows environment (CPython 3.12.16, .NET SDK 10.0.405): 177 Python core and driver tests, 87 Python adapter tests, 207 .NET core tests and 59 .NET adapter tests (530 tests total), plus all 26 framework, language and API host combinations with scripted responses, `conformance/compare.py`, `conformance/mutations.py`, `conformance/soak.py`, `conformance/limits.py`, `conformance/fitness.py` (with expanded Python reporting/adapter snapshots), and `conformance/install.py`. None of those checks needs Azure access.

Earlier on 2026-12-26 the 1.9 sources with the [live batch checks](reviews/1.1.0.md#live-acceptance-check-2026-12-26) passed `python scripts/qualify.py` in 507 s (164 Python core and driver tests, 86 Python adapter tests, 196 .NET core tests and 58 .NET adapter tests).

The gates ran on the sources of this repository's first commit.

| System | Environment | Result |
|---|---|---|
| Windows 11 (NT 10.0.26300) | CPython 3.12.13, .NET SDK 11.0.101 building for .NET 10 | Every gate passed in 1,208 s. |
| Ubuntu 24.04 (WSL2) | CPython 3.12.16, .NET SDK 10.0.405 | Every gate passed in 373 s. The core type checks and tests also passed on CPython 3.11.18 and 3.13.18. |

The hosted matrix in `.github/workflows/ci.yml` first ran on commit `a624a4a` (run 51796762890), which differs from the first commit only in the workflow file:

| Runner | Environment | Result |
|---|---|---|
| `windows-latest` | CPython 3.12.10, .NET SDK 11.0.101 | Every gate passed in 445 s. |
| `ubuntu-latest` | CPython 3.12.16, .NET SDK 11.0.101 | Every gate passed in 354 s. The core type checks and tests also passed on CPython 3.11 and 3.13. |
| `macos-latest` | CPython 3.12.10, .NET SDK 11.0.101 | Every gate passed in 278 s. This is the first macOS run. |

The hosted runners have .NET SDK 11 preinstalled, and `global.json` rolls forward to it, so they build for .NET 10 with SDK 11, as the Windows machine above does. All three built the same wheel as the local machines, byte for byte (checksum below).

The repository variable `PERTURB_HOSTED_CI` is `true`, so the matrix now runs on every push to `main` (three systems) and on every pull request (Windows and Linux).

The tests that print "Failed" during `conformance/compare.py` and `conformance/adapters.py` are expected experiment verdicts: the broken variants must fail. In particular, `false-payment` ends in a safe handoff but still fails its settlement obligation; do not weaken that check to get a green result.

Live results come from one batch run with [`live.py`](../integrations/agents/live.py) on two Azure OpenAI deployments (`gpt-5.4-nano`, Chat Completions; `gpt-6-luna`, Responses API). The batch used a commit of the 1.0.0 development sources that predates this repository, so the commit named in each record's manifest is not in this repository's history. The [integrations page](integrations.md#live-results) has the table, generated from the records in [`integrations/agents/results`](../integrations/agents/results).

Both systems built a byte-identical wheel, and so did the three hosted runners. This SHA-256 value identifies it; it is not a signature. NuGet packages record their pack time, so their checksums differ from build to build.

```text
6387d8f4cbdbf14813e85b41b4f4269e58364368888c4d696bf1f2676df9be06  perturb_agents-1.0.0-py3-none-any.whl
```

Packages built from this repository carry version 1.0.0 but already contain the changes listed under Unreleased in the [change log](../CHANGELOG.md). Those changes alter the wheel (for example its macOS classifier), so its checksum will differ from the one above.

## 1.1 progress

The [1.1 review log](reviews/1.1.0.md) records each roadmap item as it closes, with its evidence, open risks and the next acceptance test.

| Roadmap item | State | Evidence |
|---|---|---|
| Hosted CI including macOS | Done | Run 51796762890 on `a624a4a`, three systems green; see [Verification](#verification). |
| 1.1.5 Verdict field in `run.json` | Done | [ADR 0007](adr/0007-verdict-field.md). `conformance/compare.py` requires both CLIs to write the same verdict for every scripted run and both readers to reject forged ones; both test suites read the frozen 1.0.0 records in [`conformance/corpus/v1`](../conformance/corpus/v1). |
| 1.1.2 Scripted Responses API model | Done | `conformance/adapters.py` runs every reference experiment and variant on Chat Completions and the Responses API in both languages; all records are identical apart from the documented Python settlement call. |
| 1.1.4 Realistic `replace` payloads | Offline done; live pending | Adapter fixtures in both languages with tests for shape, argument access, misplaced fixtures and raising fixtures. `conformance/adapters.py` runs [`stale-status.json`](../integrations/agents/stale-status.json) through both adapters: broken and guarded fail, fixed passes, identical records. The live run needs an Azure OpenAI endpoint. |
| 1.1.1 More frameworks | Done offline; no live run | [`integrations/openai_agents`](../integrations/openai_agents), [`integrations/langgraph`](../integrations/langgraph) and [`integrations/semantic_kernel`](../integrations/semantic_kernel) run every reference experiment and variant with the scripted model: broken fails, fixed passes, and the records equal the Agent Framework host's on every API each supports. A call budget that runs out inside a tool call aborts identically on all hosts. |
| 1.1.3 Hosted agent services | Offline done; live pending | [`integrations/foundry`](../integrations/foundry) runs the refund agent as Microsoft Foundry prompt agents through `FoundryAgent`, `PerturbMiddleware` and a `FaultTransport` under the project's OpenAI client, against a scripted stand-in that rejects what the service rejects. Records equal the Agent Framework host's on the Responses API. The live run needs a Foundry project. |

## 1.2 progress

The [1.2 review log](reviews/1.2.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.2.1 Pool several runs | Done | [ADR 0008](adr/0008-pooled-and-paired-statistics.md). `perturb pool` and `run --seed` in both CLIs. Both test suites check the pooled sums, the Wilson bound and every refusal; `conformance/compare.py` pools three mixed-outcome records per side in both languages and requires the same `pool.json` and `comparison.json`. |
| 1.2.2 Paired analysis | Done | [ADR 0008](adr/0008-pooled-and-paired-statistics.md). The Python tests reproduce Newcombe's (1998) Table III for method 10 (17 of 18 rows; the 18th is a typo in the paper), the C# tests 8 of those rows, and both the exact McNemar p-value; the conformance pools pair 80 trials by seed. |
| 1.2.3 Long-running stability | Done | `conformance/soak.py` (memory, latency and leak budgets; 40 s in every qualification run, ten minutes in calibration, two hours on `74baa3c`: 1,397,288 runs, retained memory lower at the end in both SDKs, processor-time ratios 1.00) and `conformance/limits.py` (the largest record round-trips between the SDKs); see [long runs](measurement.md#long-runs) and [the largest record](measurement.md#the-largest-record). |

## 1.3 progress

The [1.3 review log](reviews/1.3.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.3.1 Fault-space exploration | Done | [ADR 0009](adr/0009-fault-exploration.md). `perturb explore`, Python `explore()` and C# `Runner.ExploreAsync`. Both test suites cover depth, minimality, where each effect goes, custom faults, a failing control, the bounds and the writer; `conformance/compare.py` explores five definitions in both variants with both CLIs, requires byte-identical `explore.json` and finding files, matches the refund search to [`conformance/explore.golden.json`](../conformance/explore.golden.json), and runs the finding against both agents. |
| 1.3.2 Exploration report | Done | `explore.html` from both CLIs and both writers. Both test suites check that the first trial showing each verdict becomes the evidence, with ordinal metrics, and that the report embeds the same document as `explore.json`; `conformance/compare.py` requires byte-identical `explore.html` for every exploration, and `conformance/install.py` finds the template in the built packages. The Python CSP test hashes the report's inline script and styles. Checked in a browser at 320 px and desktop width, light and dark. |
| 1.3.3 Exploring agents that vary | Done | [ADR 0010](adr/0010-exploring-agents-that-vary.md). Both test suites explore a scripted model that takes another path in some trials (a finding that failed in 1 of 3 trials, two candidates whose fault missed, three varied calls left unexplored) and a control that fails once during the search, and compare their document with [`conformance/explore-varied.json`](../conformance/explore-varied.json), which `conformance/compare.py` validates against the schema. The explorations of the built-in agents are unchanged. |

## 1.4 progress

The [1.4 review log](reviews/1.4.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.4.1 Stream cuts | Done | `cut` in `FaultTransport` and `FaultHttpHandler`. The adapter tests drive the real OpenAI SDK in each language through a scripted server-sent event stream and a scripted completion: a cut stream yields one to three of its four chunks, in order, and then the SDK's own transport error with no retry; a cut completion is retried as a lost connection until the attempts run out, and a cut limited to the first attempt lets the retry succeed. `conformance/adapters.py` runs them against the hash-locked SDKs. |
| 1.4.2 Concurrent calls | Done | [ADR 0011](adr/0011-concurrent-calls.md). Both test suites run a cart that two members fill at once, with the first member slower to start: the control's trace is member 1's calls then member 2's, `defer` on the first save interleaves member 2's load and save and loses an item, `defer` on the first load passes, a commit moved out of order in a record without `defer` is rejected, and nested or overlapping members end the arm as Infrastructure Error. The built-in `cart` scenario runs [`experiments/cart.json`](../experiments/cart.json) through both CLIs with identical records (broken fails, fixed passes), and exploring it finds the deferred save on the broken agent and nothing on the fixed one. |
| 1.4.3 Exploring cuts and orders | Done | [ADR 0012](adr/0012-exploring-cuts-and-orders.md). Both engine test suites explore the built-in cart from [`experiments/explore/cart.json`](../experiments/explore/cart.json), which names no `defer`: 123 candidates and 4 findings on the broken agent, the first the deferred save and the second an order that holds two calls, and 140 passing candidates on the fixed agent; `defer` goes only on calls in a gather of two or more members. Both adapter test suites explore a streamed answer through the real OpenAI SDK with the HTTP kinds registered: 3 findings on the broken agent, all ending in a `cut`, 12 passing candidates on the retrying agent, and the same `conformance/explore-cut.json`, since 1.5.1 [`conformance/explore-model.json`](../conformance/explore-model.json). `conformance/compare.py` explores the new definition through both CLIs with identical files and reproduces its first finding. |

## 1.5 progress

The [1.5 review log](reviews/1.5.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.5.1 Truncated responses | Done | [ADR 0013](adr/0013-model-response-faults.md). `truncate` in `FaultTransport` and `FaultHttpHandler`. Both adapter test suites serve the 9 bodies of [`conformance/truncate.json`](../conformance/truncate.json) and get the stated rewrites, with the two defect cases ending as Infrastructure Error. Through the real OpenAI SDK in each language, Chat Completions and Responses, streamed and not, read `one two t` with the length stop and no tool call, with no retry. Exploring a streamed answer gives 6 findings ending in `cut` or `truncate` on the agent that trusts every answer and 20 passing candidates on the one that retries on a length stop, in the same [`conformance/explore-model.json`](../conformance/explore-model.json). |
| 1.5.2 Malformed tool calls | Done | `malformed_arguments` in `FaultTransport` and `FaultHttpHandler`. Both adapter test suites serve the 8 bodies of [`conformance/malformed-arguments.json`](../conformance/malformed-arguments.json) and get the stated rewrites. `conformance/adapters.py` runs [`malformed-call.json`](../integrations/agents/malformed-call.json) on all 10 hosts and requires each framework's reaction from the trace: Agent Framework (both languages and the Foundry host) enters the tool and returns the error, the OpenAI Agents SDK and Semantic Kernel return it without running the tool, LangGraph drops the call and fails, and the fixed LangGraph host, which answers invalid calls, passes; hosts of one reaction produce identical records. Exploring the streamed answer adds `malformed_arguments` candidates that pass: 15 broken and 25 fixed. |
| 1.5.3 Filtered content | Done | `content_filter` in `FaultTransport` and `FaultHttpHandler`: `truncate` with nothing kept and the filter stop. Both adapter test suites serve the 9 bodies of [`conformance/content-filter.json`](../conformance/content-filter.json) and get the stated rewrites. Through the real OpenAI SDK in each language, Chat Completions and Responses, streamed and not, read an empty answer with `content_filter` or `incomplete` for `content_filter`, with no retry. Exploring the streamed answer finds 9 failures on the agent that trusts every answer, the first an empty filtered answer, in 18 candidates; the agent that asks again on a filter stop passes all 36. |

## 1.6 progress

The [1.6 review log](reviews/1.6.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.6.1 Filtered replies through the frameworks | Done | [ADR 0014](adr/0014-content-filters-through-frameworks.md). `conformance/adapters.py` runs [`filtered-reply.json`](../integrations/agents/filtered-reply.json) on all 10 hosts and requires each framework's reaction from the broken trace: Agent Framework (both languages and the Foundry host), LangGraph and Semantic Kernel are silent and end without a reply; the OpenAI Agents SDK raises, and its broken host refunds twice. Every fixed host hands off with the same record, and each broken reaction compares as `improved`. |
| 1.6.2 Filtered prompts | Done | `prompt_filter` in `FaultTransport` and `FaultHttpHandler`. Both adapter test suites answer three model paths with the status and body of [`conformance/prompt-filter.json`](../conformance/prompt-filter.json) without sending, and fail closed on embeddings. Through the real OpenAI SDK in each language, all four surfaces raise the bad-request error with code `content_filter`, with no retry. `conformance/adapters.py` runs [`filtered-prompt.json`](../integrations/agents/filtered-prompt.json) on all 10 hosts with one record per variant: every broken host refunds twice, every fixed host hands off. Exploring the streamed answer runs 21 candidates with 12 findings on the broken agent and 49 passing on the fixed one. |
| 1.6.3 Exploring through the frameworks | Done | Every reference host takes `--explore`, `--depth` and `--budget`. `conformance/adapters.py` explores [`safety.json`](../integrations/agents/safety.json) at depth 1 in both variants on all 10 hosts: the same 26 candidates everywhere, no finding on a fixed host, and on each broken host a lost refund reply and a filtered prompt after the refund. The OpenAI Agents SDK adds the filtered reply, and the truncated reply on the Responses API only ([exploring through the frameworks](integrations.md#exploring-through-the-frameworks)). |

## 1.7 progress

The [1.7 review log](reviews/1.7.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.7.1 Capabilities from annotations | Done | [ADR 0015](adr/0015-tools-over-mcp.md). Python `perturb.adapters.mcp.operations` and C# `McpTools.Operations` derive the operations of the 4 accepted lists of [`conformance/mcp-tools.json`](../conformance/mcp-tools.json) in order and refuse its 12 rejected lists, in both test suites. The real `mcp` 2.3.0 `ListToolsResult`, its tools and its wire JSON give the same operations. |
| 1.7.2 The refund agent over MCP | Done | `--tools mcp` on both Agent Framework hosts serves the refund tools from an in-memory MCP server through the framework's own client, with the operations from `tools/list`. `conformance/adapters.py` runs every experiment, the stop run and the exploration of `safety.json` on both MCP hosts and APIs, 14 hosts in all, with the records, reactions and findings of the function-tool hosts. The scripted models read an `isError` result, which the .NET client passes to the model as JSON, as a failed tool ([tools over MCP](integrations.md#tools-over-mcp)). |
| 1.7.3 Tool errors over MCP | Done | `--instrument server` wraps the server's tools, so a fault fails inside the server; the hosts' `rpc_error` kind becomes a JSON-RPC error. `conformance/adapters.py` runs [`server-error.json`](../integrations/agents/server-error.json) on the four MCP hosts with one record per variant and requires what each model read: `Error: Function failed.` for both under Agent Framework Python; the `isError` result as JSON, and `Error: Function failed.` for the JSON-RPC error, in .NET. The two server-side hosts run the whole matrix, 18 hosts in all ([tool errors over MCP](integrations.md#tool-errors-over-mcp)). |

## 1.8 progress

The [1.8 review log](reviews/1.8.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.8.1 MCP over Streamable HTTP | Done | [ADR 0016](adr/0016-faults-on-mcp-traffic.md). Python `WireTransport` and C# `McpWireHandler` fail MCP tool calls on the client's HTTP traffic; both suites run the 12 requests of [`conformance/mcp-wire.json`](../conformance/mcp-wire.json). `--transport http --instrument wire` serves the tools over Streamable HTTP in process; `conformance/adapters.py` runs both wire hosts on both APIs, 22 hosts in all, with the in-memory MCP records except where the Python client's connection closes or it refuses a malformed call ([MCP over Streamable HTTP](integrations.md#mcp-over-streamable-http)). |
| 1.8.2 Lost connections | Done | A lost reply or timeout ends Agent Framework Python's MCP connection for the rest of the run, which hides the broken variant's second refund in `ack-loss` and leaves `stale-status` Not Exercised; the .NET client fails only the call. The gate requires no tool call after the injection on the Python wire host ([lost connections](integrations.md#lost-connections)). |
| 1.8.3 Lost sessions | Done | [`session-lost.json`](../integrations/agents/session-lost.json) on both wire hosts, stateless and with `--sessions`, both APIs: stateless clients report an error; Agent Framework Python with sessions sends the refund again on a new session, so the guarded variant refunds twice; the .NET client keeps the lost session and no tool works after it ([lost sessions](integrations.md#lost-sessions)). |

## 1.9 progress

The [1.9 review log](reviews/1.9.0.md) records each item as it closes.

| Roadmap item | State | Evidence |
|---|---|---|
| 1.9.1 A2A on the wire | Done | [ADR 0017](adr/0017-faults-on-a2a-traffic.md). Python `perturb.adapters.a2a.WireTransport` and C# `A2AWireHandler` fail messages to named remote agents on the A2A client's HTTP traffic, including the new kind `task_failed`; both suites run the 14 requests of [`conformance/a2a-wire.json`](../conformance/a2a-wire.json). |
| 1.9.2 Delegating hosts | Done | `--tools a2a --instrument wire` delegates each refund tool to a remote agent in process, through the framework's own A2A client. `conformance/adapters.py` runs both A2A hosts on both APIs, 26 hosts in all, with the records and exploration findings of the function-tool hosts; a malformed call never reaches the wire ([agents that call agents](integrations.md#agents-that-call-agents)). |
| 1.9.3 Failed delegations | Done | [`task-failed.json`](../integrations/agents/task-failed.json) on both A2A hosts, both APIs: Agent Framework Python passes the model its own request for a failed task, so no variant refunds and every variant fails; the .NET client passes the status message, and every variant refunds once ([failed delegations](integrations.md#failed-delegations)). |

## 1.10 progress

The [semantic checks review](reviews/1.10.0.md) records the v1 slice. On Windows the two CLIs find the same wrong-citation failure in three candidates. Fresh state and matching values are necessary but cannot establish the time, scope or provenance of an observation. Next test: accept a correct answer as true while rejecting its justification when the matching source arrives only later.

Local `python scripts/qualify.py` passed in 1,111 seconds (627 tests, existing 26-host matrix, four scripted Agent Framework final-reply paths). This does not qualify other platforms or a live deployment.

## Open items

Before publishing the packages:

1. Choose and reserve package names on PyPI and nuget.org, and set up signing. [Releasing](releasing.md) records the name survey of 2026-12-25, the import-name decision the owner has to make, and the publishing checklist.

The [live acceptance check](reviews/1.1.0.md#live-acceptance-check-2026-12-26) found no signed-in Azure CLI account, configured Foundry test project or Azure OpenAI endpoint. This is separate from hosted CI. The [roadmap](../ROADMAP.md) still requires the Foundry and realistic `replace` live runs.

## 1.11 progress

[Semantic evidence](reviews/1.11.0.md) is opt-in. On Windows, 65 shared CLI cases matched in both directions; the two paired transformations both fail under the broken workflow and pass under the correction. The proposal path uses real SDK parsers but scripted responses, not a live model. `python scripts/qualify.py` passed in 939 seconds (825 tests, 10 mutation controls). Next: [distinguish overlapping attempts](../ROADMAP.md#fault-model-next-acceptance-tests) before extending the serialized effect model.

## 2.0 progress

Three independent architecture reviews produced the [2.0.0 roadmap](../ROADMAP.md#200--proof-not-agreement) ([synthesis](reviews/2.0.0-roadmap.md), [ADR 0020](adr/0020-road-to-2.md), epic [#31](https://github.com/yoichiozaki/perturb/issues/31) with themes #32–#41).

1.12, first slice: both v1 readers refused records their own runtime writes when a younger deferred write of one operation and agent committed. The commit now binds to the call whose `response_loss` selection matches the next event. [`conformance/commit-binding.json`](../conformance/commit-binding.json): both runtimes write the four valid records byte for byte; both readers accept them and refuse four forgeries; the pre-fix readers refused three of the four valid records (Python and C#, checked locally). Next test: record the attempt in `perturb.dev/v3alpha1` so two calls with identical selections can be told apart (#33).

1.12, second slice (#36, slice A): `perturb pool --bound BP [--confidence BP]` writes `assurance` and exits by its verdict. The required count is exact integer arithmetic (500 bp at 95% needs 59, 100 bp needs 299, 1500 bp needs 19). [`conformance/assurance.json`](../conformance/assurance.json) has 23 cases that both test suites read. `conformance/compare.py` `verify_bounds()` ran both CLIs on two parity records and three archived live records (one with `--confidence 9900`, one with `--before`) and required equal `assurance` objects. The archived `gpt-5.4-nano` broken refund record, which passed 20 of 20, exits 3 (`too_few`) under `--bound 500` in both CLIs; the `gpt-6-luna` broken record exits 1 (`failure`). Out-of-range bounds exit 2. The names follow `stats.json` (`evaluated`, `failed`) rather than the issue draft, and the reasons are `failure`, `attrition`, `too_few` and `uniform`. Next test: slice B, definitions that declare `sampling`, per-check `tolerance` and `confidence` in v3 (#36, 1.15).

1.12, third slice (#33): a definition that states `perturb.dev/v3alpha1` records the attempt behind each `inject` and `commit` (`call`) and whether an injection ended its call (`stop`); `v1` records are unchanged byte for byte. Both runtimes first reproduced the three documented v1 gaps on one definition each: a `limit: 1` `response_loss` that two deferred writes selected lost two replies; a custom kind that stopped its call before a later `fail` rule produced a record both v1 readers refused; and two calls with equal selections could not be told apart. [`conformance/attempts.json`](../conformance/attempts.json) holds five valid records that both runtimes write byte for byte (the first loses one reply under v3; the second is accepted) and twelve forgeries that both readers and both CLIs refuse with exit 2. `conformance/compare.py` `verify_attempts()` runs every built-in definition as v3 in both CLIs and requires the record, without `call` and `stop`, to equal the v1 record. Four new mutation controls (two per runtime: an unchecked `call` target and a `limit` consumed at selection) are each caught. [`conformance/fault-pairs.json`](../conformance/fault-pairs.json) rebuilds the 134 ordered pairs of the [1.9 fault model review](reviews/1.9.0.md#fault-model-review): both runtimes write the same v3 record for each pair and both readers accept all 134, while v1 refuses exactly the 19 that start with a failing custom kind, as in 1.9. `conformance/limits.py` found that both readers refused the densest v3 record their runtimes write (409,600 events, 80.1 MiB, 2,485,627 commas against an allowance of 2,125,312); the allowance is now seven values per event and the gate writes and cross-reads that record in both SDKs. Exploration refuses v3, pools and comparisons refuse to mix v1 and v3 records, and v3 does not authenticate records. Next test: carry the attempt into exploration findings and `Receipt.unknown`, then let semantic facts name the `call` (#33, remaining).

1.13, first slice (#33, exit test): the v3 check `committed` compares the attempt an agent names (a metric) with the record's commits, and the new built-in target `inflight` sends one order's refund twice at once ([ADR 0021](adr/0021-attempt-evidence.md)). With [`experiments/attempts/inflight.json`](../experiments/attempts/inflight.json) `defer` holds the first request and the second posts: in all three treatments of both CLIs the broken agent names call 1 while call 3 committed (`check-4`, exit 1), and the fixed agent names call 3 (exit 0). [`inflight-v1.json`](../experiments/attempts/inflight-v1.json), with the v1 checks for one refund and one reply, passes both variants: the negative control. Rewriting the treatments' commits to name the held call makes both readers refuse each record (exit 2), because the recomputed check no longer matches the recorded outcome. The four records match across CLIs; `verify_inflight()` in `conformance/compare.py` repeats all of this. Mutations that make the check always pass are caught in both SDKs (16 controls in total). Next test: `Receipt.unknown`, so a write whose effect the simulator cannot determine stays distinct from zero and one, and exploration over v3 definitions (#33).

1.13, second slice (#33): exploration accepts v3 definitions. `explore.json` states the design's `apiVersion`, its evidence rows carry `call` and `stop` (the C# writer had dropped both, which the byte comparison caught on the first run), and findings stay v3 definitions; `spec/explore.schema.json` admits `perturb.dev/v3alpha1` and requires each version's event shape. Explored from its checks, [`inflight.json`](../experiments/attempts/inflight.json) gives 10 candidates on the broken agent with three findings, all `check-4`: `fail`, `timeout` and `defer` on the first refund request. The fixed agent has six findings (a failed or timed-out status read is unhandled; losing both requests posts no refund) and none fails `check-4`. Negative control: explored as v1, the broken agent has four findings and the fixed agent six, every broken finding is also a fixed finding, and every single fault on the first request passes: without attempt evidence the search ranks the agents the wrong way round. `verify_attempt_exploration()` in `conformance/compare.py` requires identical files from both CLIs and that the held finding fails the broken agent and passes the fixed one in both. The C# test that sets the process-wide `PERTURB_STOP` now runs alone, after the parallel classes: run beside them, it stopped the fault-pair test in about one full-suite run of three. Next test: `Receipt.unknown` (#33).

## Resume here

1. Read [AGENTS.md](../AGENTS.md), the [known limitations](known-limitations.md), the [1.0.0 reviews](reviews/1.0.0.md) and the review logs for [1.1](reviews/1.1.0.md), [1.2](reviews/1.2.0.md), [1.3](reviews/1.3.0.md), [1.4](reviews/1.4.0.md), [1.5](reviews/1.5.0.md), [1.6](reviews/1.6.0.md), [1.7](reviews/1.7.0.md), [1.8](reviews/1.8.0.md) and [1.9](reviews/1.9.0.md).
2. Run `python scripts/qualify.py` from a virtual environment. Every gate must pass before a commit. If your pip configuration delays new releases (for example `uploaded-prior-to`), set `PIP_CONFIG_FILE` to the null device for the run: the locks pin exact artifacts by hash.
3. For a [live batch](integrations.md#live-batches), commit first, then use `integrations/agents/live.py` with fresh output per host and deployment. Review the records before adding them to `integrations/agents/results` and regenerate the tables with `integrations/agents/table.py --write README.md docs/integrations.md`.
4. Pick the next roadmap item and write its exit test first.
