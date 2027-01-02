# Development status — 2027-01-01

**Version 2.0.0-rc.1, with the work of roadmap 1.1 to 1.20 and the frozen `perturb.dev/v3` in the [change log](../CHANGELOG.md); not published to PyPI or nuget.org.** The initial release passed the [qualification matrix](#verification); the latest changes have not been verified on hosted runners. Live acceptance is still open for [1.1.3 and 1.1.4](reviews/1.1.0.md#live-acceptance-check-2026-12-26). Publication also needs reserved package names and signing. The Python import name and command, both `perturb`, are also used by an unrelated project on PyPI.

## Fault model reassessment

The [review](reviews/1.9.0.md#fault-model-review) distinguishes fault placement, exposure, independent evidence and search coverage. The v1 model supports instrumented interactions, not arbitrary failure histories. Both SDKs now verify built-in terminal sequences and refuse to pass empty searches or attribute an unhandled signal to an unexercised combination. A local 161-case differential probe found matching results, including 19 of 134 ordered pairs that still cannot be verified in v1 because custom handler returns are not recorded; `perturb.dev/v3` records them and verifies all 134 ([`conformance/fault-pairs.json`](../conformance/fault-pairs.json)). HTTP effects may mask one another; same-name deferred writes can remain ambiguous. [Next acceptance tests](../ROADMAP.md#fault-model-next-acceptance-tests) begin with per-effect evidence.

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
| Packages for both languages are built and installed in a clean environment. | The gates build a wheel and three NuGet packages, then install each into an empty environment with only the local `dist` folder as the package source and run a full experiment and the samples from it ([`conformance/install.py`](../conformance/install.py)). The TypeScript preview's `npm pack` tarball installs the same way, offline into an empty npm project. | Packages are not signed. |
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

Packages built from this repository carry version 2.0.0-rc.1 (`2.0.0rc1` in the wheel) and contain the changes listed under 2.0.0-rc.1 and earlier in the [change log](../CHANGELOG.md). Those changes alter the wheel (for example its macOS classifier), so its checksum differs from the 1.0.0 one above.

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

## Findings that moved (#87)

`compare-search` recognizes shifted findings through a shared control-call alignment in Python, C# and TypeScript. JSON, JUnit, CLI and HTML reports identify moved findings; exact identity takes precedence. After merging #76, the hosted failure's missing .NET scratch fixture and shared-CLI baseline mismatch were fixed; the moved vector remains unchanged. The local conformance host catches injected lookup and refund faults; after a lost-response retry succeeds, it ends that business sequence rather than starting another refund. The complete moved-vector search needs 98 candidates. `python -m pytest python/tests/test_compare_search.py --durations=10` passed (27 tests, 0.94 s; the 19-test main baseline was 1.10 s). `verify_moved_search_comparison` passed across all three CLIs. `python scripts/qualify.py --quick` passed on 2026-12-30 in 163 seconds (1,543 Python tests and 1,569 .NET tests; TypeScript build and tests passed). Next acceptance test: hosted qualification on the pushed merge commit.

After merging `main` at `4a3e972`, the 26 `ProposalProfile` failures in CI run 52798625452 were resolved by main's `07dc86e`: v3 facts include a call number that v2 facts do not, so the test removes that field before comparing them. This is a #78 integration issue, not a moved-finding behavior change. `dotnet test dotnet/Perturb.Extensions.AI.Tests -c Release` passed 354 tests, the three CLIs passed the unchanged moved-finding vectors, and `python scripts/qualify.py --quick` passed in 155 seconds from a virtual environment (1,852 Python and 1,903 .NET core tests, TypeScript build and tests). The full hosted qualification and adapter mutation gates remain the next acceptance test.

## 2.0 progress

Three independent architecture reviews produced the [2.0.0 roadmap](../ROADMAP.md#200--proof-not-agreement) ([synthesis](reviews/2.0.0-roadmap.md), [ADR 0020](adr/0020-road-to-2.md), epic [#31](https://github.com/yoichiozaki/perturb/issues/31) with themes #32–#41).

1.12, first slice: both v1 readers refused records their own runtime writes when a younger deferred write of one operation and agent committed. The commit now binds to the call whose `response_loss` selection matches the next event. [`conformance/commit-binding.json`](../conformance/commit-binding.json): both runtimes write the four valid records byte for byte; both readers accept them and refuse four forgeries; the pre-fix readers refused three of the four valid records (Python and C#, checked locally). Next test: record the attempt in `perturb.dev/v3alpha1` so two calls with identical selections can be told apart (#33).

1.12, second slice (#36, slice A): `perturb pool --bound BP [--confidence BP]` writes `assurance` and exits by its verdict. The required count is exact integer arithmetic (500 bp at 95% needs 59, 100 bp needs 299, 1500 bp needs 19). [`conformance/assurance.json`](../conformance/assurance.json) has 23 cases that both test suites read. `conformance/compare.py` `verify_bounds()` ran both CLIs on two parity records and three archived live records (one with `--confidence 9900`, one with `--before`) and required equal `assurance` objects. The archived `gpt-5.4-nano` broken refund record, which passed 20 of 20, exits 3 (`too_few`) under `--bound 500` in both CLIs; the `gpt-6-luna` broken record exits 1 (`failure`). Out-of-range bounds exit 2. The names follow `stats.json` (`evaluated`, `failed`) rather than the issue draft, and the reasons are `failure`, `attrition`, `too_few` and `uniform`. Next test: slice B, definitions that declare `sampling`, per-check `tolerance` and `confidence` in v3 (#36, 1.15).

1.12, third slice (#33): a definition that states `perturb.dev/v3alpha1` records the attempt behind each `inject` and `commit` (`call`) and whether an injection ended its call (`stop`); `v1` records are unchanged byte for byte. Both runtimes first reproduced the three documented v1 gaps on one definition each: a `limit: 1` `response_loss` that two deferred writes selected lost two replies; a custom kind that stopped its call before a later `fail` rule produced a record both v1 readers refused; and two calls with equal selections could not be told apart. [`conformance/attempts.json`](../conformance/attempts.json) holds five valid records that both runtimes write byte for byte (the first loses one reply under v3; the second is accepted) and twelve forgeries that both readers and both CLIs refuse with exit 2. `conformance/compare.py` `verify_attempts()` runs every built-in definition as v3 in both CLIs and requires the record, without `call` and `stop`, to equal the v1 record.

Four new mutation controls (two per runtime: an unchecked `call` target and a `limit` consumed at selection) are each caught. [`conformance/fault-pairs.json`](../conformance/fault-pairs.json) rebuilds the 134 ordered pairs of the [1.9 fault model review](reviews/1.9.0.md#fault-model-review): both runtimes write the same v3 record for each pair and both readers accept all 134, while v1 refuses exactly the 19 that start with a failing custom kind, as in 1.9. `conformance/limits.py` found that both readers refused the densest v3 record their runtimes write (409,600 events, 80.1 MiB, 2,485,627 commas against an allowance of 2,125,312); the allowance is now seven values per event and the gate writes and cross-reads that record in both SDKs. Exploration refuses v3, pools and comparisons refuse to mix v1 and v3 records, and v3 does not authenticate records. Next test: carry the attempt into exploration findings and `Receipt.unknown`, then let semantic facts name the `call` (#33, remaining).

1.13, first slice (#33, exit test): the v3 check `committed` compares the attempt an agent names (a metric) with the record's commits, and the new built-in target `inflight` sends one order's refund twice at once ([ADR 0021](adr/0021-attempt-evidence.md)). With [`experiments/attempts/inflight.json`](../experiments/attempts/inflight.json) `defer` holds the first request and the second posts: in all three treatments of both CLIs the broken agent names call 1 while call 3 committed (`check-4`, exit 1), and the fixed agent names call 3 (exit 0). [`inflight-v1.json`](../experiments/attempts/inflight-v1.json), with the v1 checks for one refund and one reply, passes both variants: the negative control. Rewriting the treatments' commits to name the held call makes both readers refuse each record (exit 2), because the recomputed check no longer matches the recorded outcome. The four records match across CLIs; `verify_inflight()` in `conformance/compare.py` repeats all of this. Mutations that make the check always pass are caught in both SDKs (16 controls in total). Next test: `Receipt.unknown`, so a write whose effect the simulator cannot determine stays distinct from zero and one, and exploration over v3 definitions (#33).

1.13, second slice (#33): exploration accepts v3 definitions. `explore.json` states the design's `apiVersion`, its evidence rows carry `call` and `stop` (the C# writer had dropped both, which the byte comparison caught on the first run), and findings stay v3 definitions; `spec/explore.schema.json` admits `perturb.dev/v3alpha1` and requires each version's event shape. Explored from its checks, [`inflight.json`](../experiments/attempts/inflight.json) gives 10 candidates on the broken agent with three findings, all `check-4`: `fail`, `timeout` and `defer` on the first refund request. The fixed agent has six findings (a failed or timed-out status read is unhandled; losing both requests posts no refund) and none fails `check-4`. Negative control: explored as v1, the broken agent has four findings and the fixed agent six, every broken finding is also a fixed finding, and every single fault on the first request passes: without attempt evidence the search ranks the agents the wrong way round. `verify_attempt_exploration()` in `conformance/compare.py` requires identical files from both CLIs and that the held finding fails the broken agent and passes the fixed one in both. The C# test that sets the process-wide `PERTURB_STOP` now runs alone, after the parallel classes: run beside them, it stopped the fault-pair test in about one full-suite run of three. Next test: `Receipt.unknown` (#33).

1.13, third slice (#33): `Receipt.unknown(value)` / `Receipt<T>.Unknown(value)` lets a host say it cannot tell whether a write changed state. A v3 run records an `unknown` event naming the call where a commit would go; it takes the call's one commit, and no `response_loss` follows it. The `committed` check is three-valued: with m the named attempt, C the commits and U the unknown effects of the operation, it passes when m is in C, is open (`missing-N`) when m is in U or when m is 0 with C empty and U not, and fails otherwise. Two new records in [`conformance/attempts.json`](../conformance/attempts.json) are written byte for byte by both runtimes: a committed first writer loses its reply under a `limit: 2` rule and the second writer's unknown effect consumes nothing; a held writer that commits after an unknown one leaves the check open (`incomplete`). Three new forgeries (a commit or a `response_loss` after an unknown effect, and an unknown effect in a v1 record) are refused by both readers, and `verify_attempts()` now replays all 22 vectors through both CLIs with identical output.

Negative controls: the same definitions under v1 end as Infrastructure Error in both runtimes; a record whose unknown effect is relabelled as a commit contradicts its recomputed verdict and is refused; two more mutation controls per SDK (the check ignoring unknown effects, and a reader that applies a loss after an unknown effect) are caught, 20 in total, and the control that makes the check always pass now targets the three-valued code. A partial effect is not a receipt state: the host commits and reports what posted as metrics. Next test: the remaining exit-test cases of #33 (`late`, `retry`, `missing`), then theme 3 (#34).

1.13, fourth slice (#33, exit test complete except facts): three definitions in [`experiments/attempts`](../experiments/attempts) finish the two-refunds cases, each run in all three treatments of both CLIs with identical records. Late ([`inflight-late.json`](../experiments/attempts/inflight-late.json): first request held, second refused) commits call 1, both agents name it and pass (exit 0). Missing ([`inflight-missing.json`](../experiments/attempts/inflight-missing.json): first held, `refund_status` replaced by `unavailable`) commits call 3; the broken agent names call 1 and fails (`check-4`, plus `miss-2` because it never reads the status), and the fixed agent, which can no longer read the posted attempt, reports no `credited` metric, so the check is open (`missing-4`, exit 3) rather than passed: the scenario now omits the metric when the status read is replaced. Retry ([`inflight-retry.json`](../experiments/attempts/inflight-retry.json), new target `inflight-retry`, in which each agent sends a request once more after an injected failure): first held, second times out, its retry posts as call 6; the broken agent names call 1 and fails (exit 1), the fixed agent names call 6 and passes.

Negative control: [`inflight-retry-v1.json`](../experiments/attempts/inflight-retry-v1.json), the same faults with the v1 checks, passes both agents with the same three refund calls and one commit. The existing `inflight` records and explorations are unchanged, because `inflight` keeps `retry` off. `verify_inflight()` checks every case by exit code, commit and metric; `test_refunds_in_flight_late_missing_and_retried` / `RefundsInFlightLateMissingAndRetried` repeat it in each SDK, and the C# mutation gate now copies the new definitions and expects 15 tests. Still open in #33: semantic facts that name the `call` (theme 4, #35). Next test: theme 3, a rule that changed nothing (#34).

1.14, first slice (#34): every v3 `inject` states its `exposure` (`applied`, `ineffective` or `unknown`), and a treatment whose rule fired but never applied is Not Exercised with `unexposed-N` ([ADR 0022](adr/0022-exposure.md)). The runtime attests the built-in kinds (`defer` applies only if another call, mark or commit happened while it waited); a continuing custom kind is `unknown` until its adapter calls `session.expose` / `trial.Expose`. The HTTP adapters compare the rewritten body with the original serialized the same way, and record a rewrite of a non-2xx response, and every effect before the last on one request, as ineffective; the MCP adapters report `session_lost` applied with the 404 and ineffective when a later rule ends the call. Reproduced first on the real hosts: `malformed_arguments` aimed at model invocation 3, whose reply is the final answer, passed both variants of the Agent Framework hosts in v1 although nothing changed.

Exit test in `conformance/adapters.py`: [`malformed-call-v3.json`](../integrations/agents/malformed-call-v3.json), [`malformed-text.json`](../integrations/agents/malformed-text.json) and [`malformed-text-v1.json`](../integrations/agents/malformed-text-v1.json) on the Python and .NET Agent Framework hosts over Chat Completions and Responses in both variants (24 runs, identical records per definition and variant): aimed at the refund call the fault is applied and the v3 record without `call`, `stop` and `exposure` equals the v1 record (exit 0); aimed at the answer, v1 passes every treatment (exit 0) and v3 records each injection as ineffective and each treatment as Not Exercised (exit 3). #34 expected the broken host to fail and the fixed one to pass on the malformed call; both variants of these hosts return the parse error to the model and pass, so the exit test shows the exposure contrast. Deviation from #34: `unexposed-N` gives Not Exercised, like `miss-N`, not Inconclusive; both exit 3. Vectors: [`conformance/attempts.json`](../conformance/attempts.json) gains a deferral with nothing to pass (v1 passes it), a custom handler that raises (Infrastructure Error, injection `unknown`) and four forgeries (9 valid, 19 forged, all replayed alike by both CLIs); `custom-continue-then-fail` is now Not Exercised; 48 of the 134 [fault pairs](../conformance/fault-pairs.json) went from Passed to Not Exercised, each with `defer` alone on its call or an unreported custom continue.

The rewriting-fault fixtures state each rewrite's exposure, which both adapter suites require, and both suites test two effects on one request, `session_lost` with and without a later `fail`, and `expose` from a custom handler, including reports that wait for nothing (Infrastructure Error). Negative controls: eight new mutation controls (four per SDK: the evaluation ignoring exposure, `expose` always applied, a deferral always applied, a reader accepting a non-applied stop) are caught, plus one per SDK for the review fix below, 30 in total; the forgery for the last one was first refused for a different reason (its claimed pass contradicted the recomputed verdict) and now claims Not Exercised, so only the stop rule refuses it. `conformance/limits.py`: the densest v3 record, whose workload now reports every custom effect as ineffective, is 84.4 MiB with 2,667,827 commas; the pre-decode allowance is now eight values per event.

A code review of the slice found three defects, fixed before push: (1) both readers refused a record they write themselves, a custom handler that raised (stop, exposure `unknown`) in an Infrastructure Error arm; readers and `run.schema.json` now allow `unknown` on a stopping custom injection only in an `aborted`, `deadline` or `infrastructure` arm, and the record is the new vector `custom-handler-raises`; (2) the C# `HoldAsync` read its start index after releasing the gate, so a concurrent call could be counted as happening during the deferral; (3) the C# HTTP and MCP adapters recorded a cancelled or stopped request as `ineffective` while Python left it `unknown`; both now leave it `unknown`, and `test_a_cancelled_request_leaves_its_effect_unknown` / `ACancelledRequestLeavesItsEffectUnknown` require it (the old C# filter fails the test). Next test: refuse two effects of one phase on one call before dispatch, naming both rules, then the public adapter port and exposure counts in `explore.json` (#34).

1.14, second slice (#34): two effects never act in one phase of one call ([ADR 0023](adr/0023-phases.md)). Every kind acts in `admit`, `dispatch` (`replace`, MCP `session_lost`), `response` (`cut`, `truncate`, `content_filter`, `malformed_arguments`, `swap_subject`) or `acknowledge` (`response_loss` only). A v3alpha1 definition is refused where it is bound to its registrations (Python `Experiment.validate(phases=...)`, `run`, `explore`; C# `Runner.Parse`, `Validate`, `RunAsync`, `ExploreAsync`) when rules i < j on one operation share a later phase, rule i is a custom kind, and their fields do not prove them apart; the message names the first pair. Custom kinds declare a phase with the handler (`perturb.phased` / `FaultPhases.Phased`), so the hosts that merge the adapters' mappings need no change. Deviations from #34: `cut` is a response effect (#34 listed it under dispatch but required `cut` + `truncate` to be refused); only a continuing rule can be masked, so `replace` + `replace`, `response_loss` + `response_loss` and `replace` + `session_lost` stay valid; acknowledge belongs to `response_loss`, which applies at commit outside rule order.

A rubber-duck review of the design before coding found that `response_loss` acts at commit (so a custom acknowledge phase would be unsound), that invocations are comparable only between rules that count the same calls, that the hosts let refusals escape as unhandled errors, and that a delegate-carried phase is lost by wrapping; the first three are fixed, the last is documented. Vectors: [`conformance/phases.json`](../conformance/phases.json), 27 rule sets with `max_calls` 4, 12 refused with the same pair and phase by both runtimes and 15 accepted, all 27 accepted under v1; both suites also check that a refused definition starts no arm and that exploration refuses before its first run. Real SDK paths: `conformance/adapters.py` `phases()` runs the Agent Framework hosts in Python and .NET with the real OpenAI client over scripted HTTP: [`cut-truncate.json`](../integrations/agents/cut-truncate.json) exits 2 for a run and `--explore`, naming faults 1 and 2, and writes nothing; [`cut-truncate-v1.json`](../integrations/agents/cut-truncate-v1.json) runs, both effects act on model call 1 and the fixed variant fails `check-1` (exit 1) with the same record in both languages; on the MCP wire hosts over Streamable HTTP, [`session-lost-replace.json`](../integrations/agents/session-lost-replace.json) exits 2 and [`replace-session-lost.json`](../integrations/agents/replace-session-lost.json) runs (Not Exercised, exit 3: the fixed agent reads no status) with the same record in both languages.

The hosts now exit 2 on a definition they cannot load or their registration refuses. The adapter suites check the phases each adapter declares, the refusal of `malformed_arguments` + `truncate`, its v1 run, and, with the handlers wrapped so their phases are lost, the slice-1 exposure (`ineffective`, `applied`, Not Exercised). None of the 134 fault pairs changed. Negative controls: six new mutation controls (three per SDK: no refusal, built-in stops treated as continuing, invocations compared across different `after` marks) are caught, 36 in total. Next test: the public adapter port that replaces `_dispatch`, `_fail` and the friend assemblies, then exposure counts in `explore.json` (#34).

1.14, third slice (#34): a public adapter port ([ADR 0024](adr/0024-port.md)). Python `perturb.Port(session)` and C# `new Port(trial)` carry `offers`, `defect`, `expose` and `note` (C# also the request's cancellation token and `Port.Interrupted`); they forward to the same dispatch as the scenario API, so no record changes. The five Python adapter modules (22 reach-ins into `Session._dispatch` and `_fail`), the four in-core C# adapters (internal `CallAsync`/`ReadAsync`/`WriteAsync` overloads, `Trial.Fail`, `Trial.Interrupted`) and `Perturb.Extensions.AI` now use only the port, and `Perturb.Extensions.AI` lost `InternalsVisibleTo`, so its compiler enforces the boundary. `conformance/fitness.py` gained three rules: a Python adapter may not touch a private member of a core class except on itself, a C# adapter in `Perturb/Adapters` may use its `Trial` only to read the registered operations while it is built, and no published adapter project may see the core's internals. Negative controls, run by hand before the commit: putting back `session._fail`, `port._session._fail`, `trial.Fail` or `Trial.Interrupted` in an adapter, or the `InternalsVisibleTo` line, makes the gate fail; the Python rule also tests itself on every run.

Third-party adapters written only against the public API: [`python/tests/test_port.py`](../python/tests/test_port.py) (7 tests) and [`dotnet/Perturb.Tests/PortTests.cs`](../dotnet/Perturb.Tests/PortTests.cs) (6 tests, in an assembly that sees no core internals) check `applied` on a changed answer and `ineffective` (Not Exercised) on a palindrome, that exploration tries an offered kind and not an unoffered one, and that a swallowed error ends the arm only when reported. Two new mutation controls drop the port's offers and are caught, 38 in total. Real SDK paths: the Agent Framework, MCP, A2A and transport adapter suites (160 Python tests on the real packages, 90 for `Perturb.Extensions.AI`) pass unchanged through the port. Next test: exposure counts in `explore.json` (#34).

1.14, fourth slice (#34): exposure counts in exploration. Each candidate of a v3alpha1 `explore.json` has `exposures`, one entry per fault with the treatments in which that rule's `inject` was `applied`, `ineffective` or `unknown`; v1 files are unchanged and the schema forbids the field there. A candidate's rule names one invocation, so the counts never exceed the treatments. `explore.html` shows them on the candidate (rendered headless in Edge: `Exposure: rule 1: 2 applied.`); its script hash in the page's Content-Security-Policy was updated, which `test_report_scripts_permitted_and_init_in_sync` checks. Tests: a depth-2 search over the port test adapter, where `fail` on the first lookup and `garble` on the second gives `[applied 2]`, `[ineffective 2]` per rule and `garble` alone `[ineffective 2]`, with a v1 negative control that has no counts (Python and C#); the unreported custom kind gives `[unknown 2]`. `compare.py` `verify_attempt_exploration()` ran both CLIs on the in-flight refund explorations and required byte-identical v3alpha1 files with the counts. Two mutation controls credit every exposure to the first rule and are caught, 40 in total. Remaining for #34: none of its obligations; `conformance/exposure.json` from the issue text is covered by `attempts.json`, `fault-pairs.json` and `phases.json`.

1.14, fifth slice (#38, slice A): a v3alpha1 `explore.json` states its search boundary and both SDKs verify it by replay ([ADR 0025](adr/0025-search-boundary.md)). Reproduced first: a search of [`inflight.json`](../experiments/attempts/inflight.json) cut at budget 2 and the full search differed only in `complete`, and nothing in either file let a reader check how much was left. `boundary` now holds the registered `kinds`, the definition's first trial (`baseline`), the sites of each frontier (`calls`, with capability, commit, gather and offers) and the counts `eligible = attempted + superset + budget + stopped`, with `incompatible` and `varied` outside; each candidate has `exposed`. The cut search reports 2 of 9 eligible, 7 over budget, 3 incompatible placements (exit 3); the full search at depth 1, 9 of 9 (6 passed, 2 violation, 1 incomplete, 8 exposed, exit 1); at depth 2, 24 of 36 with 12 supersets of findings and 16 incompatible placements; the broken agent, 10 of 10. The producer and the readers share one search skeleton (`_Search`, `Runner.Search`). Python `read_exploration`, C# `Exploration.Parse` and `perturb verify-search` in both CLIs check every candidate's evidence as a trace of its faults, check that each frontier's listed calls are the ones its evidence made, replay the search, and require the re-serialized document to equal the input.

A rubber-duck review of the first design found that counts alone are unverifiable (a forger can make them agree with each other), which is why the reader replays; implementing it found a second gap: the control frontier had no evidence in the file, so dropping a control call with the candidates on it gave a consistent, complete-looking search. `baseline` closes it, and with only the baseline check disabled both readers accept that forgery (`hidden-control-call`). A code review of the finished slice found two more defects, fixed before commit. (1) The Python reader compared values, so a count written `7.0` or `true` passed where C# refused it; it now compares the serialized documents. (2) Site facts that the evidence decides were not checked: a committed write could be relabelled as a plain call to hide its `response_loss` placements, or, with one trial, listed as uncommitted. The readers now derive an operation's capability from the faults that name it (`replace` a read, `response_loss` a write) and from any `commit` or `unknown` event, and with one trial require `committed` to equal the evidence. The review also showed a limit that this slice documents rather than closes.

Gather membership, offered kinds, and with several trials whether every trial made or committed a call appear in no stored row, so a file edited to misstate them can drop a broken agent's findings and still replay as a complete pass; [#42](https://github.com/yoichiozaki/perturb/issues/42) records those facts as evidence. Vectors: [`conformance/boundary.json`](../conformance/boundary.json) holds five searches that both CLIs write byte for byte and each reads from the other, one with its trials overridden to 1. It also holds 27 forgeries that both readers and both CLIs refuse with exit 2: among them the balanced forgery eligible 2 / budget 0 / complete / passed, reordered or dropped candidates, a budget called a stop, unreported supersets or incompatible placements, an `exposed` above the applied count, a read that commits, a committed write called a call, an unclaimed commit with one trial, an unregistered offer, counts written as `9.0` or `false`, and a v1 document. Both readers refuse each for the same reason, except the three type forgeries, which C# refuses while deserializing and Python at the final comparison. Each new forgery is accepted when only its check is disabled. `compare.py` `verify_search_boundary()` repeats all of this through both CLIs.

`explore.html` states the boundary (rendered headless in Edge) with a new script hash. Negative controls: a v1 exploration has no boundary and is byte for byte unchanged; a full search has nothing over budget and is complete. Ten mutation controls (five per SDK: eligible without the budget, a drain that finds nothing pending, a reader that skips the control frontier's evidence, one that ignores the capability the evidence decides, and one that ignores an unclaimed commit with one trial) are caught, 50 in total. Tests: 442 Python, 381 C# and 90 `Perturb.Extensions.AI`. No adapter, real SDK path or live model was involved; the searches run the built-in `inflight` simulation. Limits: replay proves consistency with the stated sites and the evidence, not authenticity (#41). Next test: #42, then same-site combinations of compatible phases (#38 slice B, 1.17); next milestone, 1.15: facts that name the `call` and domains as data (#35), then `sampling` and tolerance in definitions (#36 slice B).

1.14, sixth slice (#42): the calls a search explores are evidence ([ADR 0025 amendment](adr/0025-search-boundary.md#amendment-call-facts-are-evidence-42)).

Reproduced first, by patching the producer's `_sites` so that it wrote the slice A review's forgery itself, consistently: the broken agent's depth-1 search with refund invocation 1 moved into `varied`, `concurrent` cleared on refund invocation 2, and only the candidates that replay proposes. The reader at `3bb622b` accepted the file as `passed` and complete, while the honest search finds `fail`, `timeout` and `defer` on refund invocation 1.

Decision: what the runtime observes is evidence, and what the host declares stays a declaration.
- A `v3alpha1` `call` event made inside a gather with another member states `"gather": true`; no other event has it, and `v1` never does.
- `boundary.baseline` holds every row of the definition's run.
- The new `boundary.extended` holds trials 2 to `trials` of each extended candidate.
- Both readers rebuild every frontier from all its arms with the producer's own site rules (`_sites`, `Runner.Sites`), recompute `control` from the baseline, require an extended candidate's later trials to pass and to agree with its exposures, and compare the rebuilt sites, flags and `varied` calls with the listing.
- `kinds` and `offers` stay declarations. Recording offers per call would cost up to 64 labels × 64 characters × 256 calls × 200 rows, over 200 MiB per record against a 96 MiB limit, and would still only repeat the adapter's claim.

The same forgery written by the new producer is refused by the Python reader, `perturb verify-search` and the C# CLI, with exit 2 and "The calls listed after the control must be the ones it made".

Implementing the change found a pre-existing divergence: C# accepted `null` in place of an absent `call`, `stop` or `exposure`, which Python refused. Converters now refuse it in C#, and four forgeries pin it.

Writing the mutation controls found a second gap. The rebuild made every earlier capability forgery fail another check: `committed-write-called-a-call` now fails at the frontier, and a committed call that is not a write at "Only a write commits". So disabling the capability check was no longer caught. A sixth search, whose faults add a `replace` of `refund_status` (10 of 10: the replace candidate is incomplete with `missing-4`), and the forgery `read-called-a-call`, which relabels that read as a plain call and drops the candidate, close it. The forgery is accepted with only the capability check disabled and refused with it in place.

Vectors:
- [`conformance/attempts.json`](../conformance/attempts.json): 35 cases, 26 forged. They add `gather` stated `false`, on a commit and in `v1`, and `null` for `call`, `stop`, `exposure` and `gather`. The nine valid records gained `"gather": true` on 36 cart calls, and `compare.py` requires `gather` on exactly the calls in a gather.
- [`conformance/boundary.json`](../conformance/boundary.json): six searches and 37 forgeries:
  - a hidden gather;
  - a commit hidden across trials;
  - a site called varied;
  - a hidden extension gather;
  - an understated extension exposure;
  - dropped later trials;
  - a truncated baseline;
  - a gather erased from one baseline arm and from one later arm;
  - the read relabelled as a call.

  The reader at `3bb622b` accepts the first five, which keep the old shape.

`compare.py` ran both CLIs on every vector and they agreed:
- the six searches are byte-identical;
- both refuse the 37 forgeries and a `v1` exploration;
- the v3alpha1 records of every built-in definition are identical;
- the 35 attempt vectors replay alike.

The file grows: 32,303 → 38,393 bytes for the depth-1 search, 91,048 → 135,764 for the depth-2 search (24 later rows), and 34,459 → 56,377 for the broken agent (12 later rows).

Mutation controls: two were retired, because the readers no longer take `committed` from the listing. Thirteen are new, six Python and seven C#: a runtime that never states `gather`, a record reader that accepts `gather` other than `true` on a call, a frontier rebuilt from one control or from the first trial only, a rebuild that drops `gather`, an extension whose exposures are not compared, and the C# `null` converter removed. All 61 are caught. Tests: 460 Python, 392 C# and 90 `Perturb.Extensions.AI`.

No adapter, real SDK path or live model was involved: the vectors run the built-in `inflight` simulation.

Qualification: `python scripts/qualify.py` passed on `878b418` in 2586 seconds, in a fresh Windows copy with CPython 3.13.17 and .NET SDK 10.0.405. It ran:
- 460 Python and 392 .NET core tests;
- 160 Python adapter tests (one upstream warning) and 90 .NET adapter tests;
- 61 mutation controls, all rejected;
- `compare.py`: six boundaries across the CLIs, with 37 forgeries refused;
- the largest records round-tripped: 75.7 MiB `v1` and 84.4 MiB `v3alpha1`;
- the soak budgets.

Limits:
- A reader checks that a file agrees with itself, so records and listing edited consistently still verify.
- Offers and kinds remain host declarations.
- A wide search with many trials can write an `explore.json` over the 96 MiB a reader accepts.

Next test: same-site combinations of compatible phases (#38 slice B, 1.17). Next milestone, 1.15: facts that name the `call` and domains as data (#35), then `sampling` and tolerance in definitions (#36 slice B).

1.15, first slice (#35, slice A): facts and obligations in definitions ([ADR 0026](adr/0026-facts-and-obligations.md), [contract](../spec/contract.md#facts-and-obligations)).

Reproduced first: the stock reservation domain judged by its end state. Two orders reserve the last unit at once and `defer` holds the first hold. The broken ledger posts the held hold anyway, below zero, and the agent releases it, so [`hold-v1.json`](../experiments/stock/hold-v1.json), `max short 0`, passes both variants (exit 0) although the broken ledger held one unit twice. A `v1` check sees only the end state.

Decision:
- A `v3alpha1` definition declares the facts its host reports (`facts`: roles with slot ranges, or seals that close a history).
- Two closed operators decide obligations over them: `count` (`min`, `max`, `per`) and `permits` (`grant`, `consume`, `revoke`, `scope`). Either can be `closed` by a seal, and is open until the arm reports it complete.
- Hosts report with `session.observe` / `trial.Observe`. A fact the definition does not allow is Infrastructure Error, and a definition without `facts` records none.
- Rows state `facts` and `decisions`, and both readers re-admit the facts and recompute every decision.

Exit test, in both CLIs with identical records, replays and byte-identical explorations ([`hold.json`](../experiments/stock/hold.json), the new built-in target `stock`):
- broken exits 1: every treatment fails the `permits` check, `exhausted` at fact 3 (the held hold) after fact 2;
- fixed exits 0;
- `hold-v1.json` exits 0 in both variants (the negative control);
- exploring finds exactly one violation, `defer hold 1` (45 candidates, 414,625 bytes), and nothing in the fixed agent. The fixed search is incomplete (exit 3, 55 candidates, 490,934 bytes) only because a `defer` that changed nothing counts as missed;
- each CLI verifies the other's search.

Found while implementing:
- The Python reader required one decision per fact check in rows that ended without a decision. Such rows now keep both lists empty, in the runtime and in both readers.
- The Python exploration wrote the design without `facts`, so findings lost their declarations. The C# search rebuilt definitions with the public `Experiment.Create`, which takes no facts; the internal `Derive` keeps them.
- A first control, `min held 1`, failed both agents under two faults and was dropped.
- Two mutation controls survived at first:
  - The runtime's terminal rule survived because the host-defect test raised before the scenario completed, so no fact reached the row. The test now swallows the defect, as a framework may.
  - The reader's check for facts in a terminal row survived because its forgery also kept the decisions, which the decision count refused. The vector is now two: `terminal-row-keeps-facts` and `terminal-row-keeps-decisions`.
- The engine now imports the new core module `obligations`. `conformance/fitness.py` names it in the core layer and in the private-member scan for adapters, because `Fact` moved there from `evidence`.
- `compare.py` first expected the fixed search to pass. It is incomplete for the reason above, and the comparison now requires exactly that.

Review: a code review of the finished slice found no defects. It included a differential fuzz of 450 random designs and fact sequences: both readers made the same accept-or-refuse call on every one.

Vectors: [`conformance/facts.json`](../conformance/facts.json) holds:
- 32 operator cases;
- 13 admission cases;
- 31 definitions that both parsers refuse (the schemas refuse all but 10 that relate two fields or roles);
- the four stock runs, with anchors;
- 30 edits of a recorded run. Both readers and both CLIs refuse 28. They accept a terminal row without facts, and a fact the host left out, which no reader can detect.

`limits.py`: the densest `v3alpha1` record now also reports 64 facts per arm for 31 fact checks. It is 87.0 MiB (91% of the limit), with 2,807,933 of 3,497,360 allowed commas and 430,460 of 434,416 allowed braces, and it round-trips between the SDKs.

Mutation controls: 24 new, twelve per SDK, all caught (85 in total):
- an excess decided only once closed;
- an excess without its reference;
- an incomplete seal that closes;
- a revoke that keeps permits;
- an uncovered use that fails while open;
- scope ignored;
- admission after a seal;
- slot ranges;
- anchors;
- the runtime's terminal rule;
- the reader's terminal rule;
- decisions not recomputed.

Tests: 577 Python, 508 C# and 90 `Perturb.Extensions.AI`.

No adapter, real SDK path or live model was involved: the vectors run the built-in `stock` simulation and synthetic facts.

Limits:
- Facts are attested by the host.
- Two operators do not yet express the four `v2` profiles.

Next test: #35 slice B. Port the four semantic profiles to facts and closed operators as data (adding `matches`, `within` and `paired` as needed), reproduce the 65 shared semantic cases and 26 proposal records, and decide the kill criterion: attested SDK evaluators if eight operators cannot.

1.15, second slice (#36, slice B): sampling and tolerance in definitions ([ADR 0027](adr/0027-sampling-and-tolerance.md), [contract](../spec/contract.md#sampling-and-tolerance)).

Reproduced first: a pass that rules out nothing. The new built-in target `outage` fails the model after a refund commits. A seeded stand-in misreads the failure in about one trial in ten (983 of seeds 1–100 × trials 1–100), and the broken host refunds again under a new key. [`outage-v1.json`](../experiments/outage/outage-v1.json), 20 trials with `max refunds 1`, passes the broken host (exit 0): seed 1 first misreads at trial 28. Twenty clean trials bound the failure rate only to 16.1%, and nothing in a `v1` record says so.

Decision:
- A `v3alpha1` definition may end with `sampling` (`scripted` or `independent`), `tolerance` (10–9999 basis points, independent only) and `confidence` (5000–9999, default 9500, always written).
- Independent sampling makes every record carry `assurance` after `verdict`, the shape pools use. The run's verdict is the assurance's: failure, then attrition, then `no_tolerance`, then `repeated_seed`, then `too_few`. A run that passes every arm but has too few treatments is `incomplete`, exit 3.
- One tolerance per run replaces the issue's per-check tolerance: with no failure allowed, the smallest tolerance decides, so a per-check field adds nothing.
- `wilson95` follows the declaration. It is reported for independent runs with treatments, never for scripted ones, and by the old varied-trace rule only without a declaration.
- A declared definition owns its gate. `pool --bound` is refused. A pool of independent runs evaluates the declared tolerance over the summed counts and takes the assurance's verdict. A pool whose seeds agree modulo 10,000 is `repeated_seed`, declared or bounded.
- `compare` picks exact or Newcombe by the declaration. With a declaration, an improvement that evaluated fewer treatments than planned is `insufficient` (paired too), and a regression stays a regression.
- Exploration enumerates schedules and cannot sample, so both entry points and both `explore.json` readers refuse independent sampling.

Exit test, in both CLIs with identical records, replays both ways and identical dry-run text ([`outage.json`](../experiments/outage/outage.json), 59 trials at 5%):
- broken exits 1, with four failures (trials 28, 40, 55 and 56);
- fixed exits 0, with 59 of 59 treatments evaluated;
- [`outage-20.json`](../experiments/outage/outage-20.json) exits 3 (`too_few`, 59 needed) for both hosts;
- `outage-v1.json` with the broken host exits 0 (the negative control). Its rows are identical to the 20-trial `v3alpha1` run's, so only the declaration changes the outcome;
- pools of seeds 1, 2 and 3 at 20 trials pass the fixed host and fail the broken one (three failures), and seeds 1, 10001 and 2 are `repeated_seed`;
- a pool with `--bound` over declared records is refused (exit 2);
- the dry run states what the tolerance needs (tolerance 10 at 99.99%: 9,206 treatments, "plan at least 93 trials per run").

Found while implementing:
- C# `run --seed` rebuilt the definition with `Experiment.Create`, which takes neither facts nor sampling, so a seeded run of a declared definition lost both. It now uses `Derive` with a seed, as Python does.
- A schema edit dropped the `attempt` object's opener and broke `run.schema.json`. The schema test caught it.
- Under `pytest.raises`, a mutation that refuses nothing reports "DID NOT RAISE", which the mutation harness does not count. The refusal tests use a helper that raises `AssertionError`.
- C# `JsonElement.DeepEquals` treats `4.0` as `4`. The C# reader checks the assurance with a strict reader, and Python compares canonical JSON.
- JSON Schema counts `20.0` as an integer, so the schema accepts the `assurance-count-fraction` forgery. Both readers refuse it.

Vectors:
- [`conformance/sampling.json`](../conformance/sampling.json): 7 valid definitions with their canonical tail, 14 refused, the stand-in's draws for seeds 1–3, 7 runs, 14 edits of a recorded run (both readers and both CLIs refuse 13 and accept reordered keys), 7 pools and 2 comparisons.
- [`conformance/assurance.json`](../conformance/assurance.json) grows from 23 to 34 cases: no tolerance, failure and attrition outranking it, declared trials never `uniform`, and repeated seeds and their precedence.
- `conformance/compare.py` `verify_tolerance()` runs all of them through both CLIs, each on the other's records.

Pre-decode allowance: the assurance adds one object and ten values at the top level of a record. Both readers' fixed slack (64 objects, 8,192 values) covers it, so the limits are unchanged.

Mutation controls: 26 new, thirteen per SDK, all caught:
- no tolerance;
- repeated seeds before too few;
- the uniform rule;
- Wilson by declaration;
- attrition in a comparison;
- the reader's recomputation;
- exploration's refusal in each entry point and reader;
- the pool bound refusal;
- seed residues;
- the default confidence;
- the stand-in's rate;
- the JUnit gate.

Mutation controls in total: 111 (55 Python, 56 C#).

Tests: 656 Python, 585 C# and 90 `Perturb.Extensions.AI`. The site builds 63 pages.

No adapter, real SDK path or live model was involved: the vectors run the built-in `outage` simulation and its seeded stand-in, through both SDKs' public runtimes and CLIs.

Limits:
- Independence is the host's declaration. Shared state, provider drift or a cache between trials make the tolerance wrong, and the record still verifies.
- Chance draws are a deterministic sequence. Seeds that differ by a multiple of 1009 modulo 10,000 reuse draws shifted by trials; within 100 trials the smallest such difference is 90, so seeds from 90 consecutive values never overlap.
- A pool cannot show runs that were left out.
- The tolerance covers only the injected faults.

Next test: #35 slice B, the four `v2` profiles as data and the kill criterion. After it, #32: one reference interpreter that both SDKs' records must agree with.

1.15, third slice (#35, slice B1): semantic profiles as attested evaluators in one envelope ([ADR 0028](adr/0028-semantic-profiles.md), [contract](../spec/contract.md#semantic-profiles)).

Measured first: the kill criterion. A study prototyped the four `v2` profiles as data over closed operators against every arm record of the shared vectors.
- Six operators reproduce refund (14 arm records), authority (68) and proposal checks 2–4 (52), but only after `permits.quorum`, a check-level `settled` flag and a citation convention are added.
- They cannot express four rules the vectors never fire: the post-count override, the proposal anchor order, authority's witnessed grants and the driver's event bindings. A port would pass the vectors and silently weaken the checks.
- Policy needs a reference table, a per-arm edition, a keyed join, a quantifier and a distinct count: a query language, which ADR 0019 refuses.

The criterion fires, so the profiles stay code and get one envelope.

Decision:
- A `v3alpha1` definition names `profile` (`refund.v1`, `policy.v1` or `authority.v1` and a case). It targets the profile, states the one `replace` that delivers the case, and lists the profile's checks in order as `attested`. Both parsers refuse anything else, including facts, other checks, independent sampling and `proposal.v1`.
- The SDK's immutable evaluator, the same function that decides `v2` records, decides each attested check from the arm's facts, the facts of the trial's control and the arm's events. It adds one binding rule: a treatment's first call of the profile's read must be followed by the case's injection.
- Issues are the `v3alpha1` engine's, not a copy of `v2`'s list. A treatment's control is the previous row in both runtimes and both readers.
- Rows carry `facts` and `decisions`. Readers refuse rows that call other operations, and a host registers exactly the profile's operations.
- A profile run has stats, JUnit, HTML, `replay`, `explain`, pools and comparisons. Exploration refuses it. The `v2` commands are unchanged.

Exit test, in both CLIs with identical records and replays both ways ([`refund-stale.json`](../experiments/profiles/refund-stale.json), two trials):
- broken exits 1: `agrees` fails with `truth` at fact 4 (the reply), after fact 2 (the ledger), in both treatments;
- fixed exits 0;
- each of the 65 shared cases, as a one-trial `v3alpha1` definition, gives the verdict, outcomes, issues, facts and decisions of the C# `v2` record of that case, in both CLIs (`verify_profiles()`, 83 seconds);
- negative control: a host whose treatment's post returns no commit receipt but reports a paid ledger and the metric `paid` 1. A definition that checks `min paid 1` passes it, and the profile fails `posted` (`post-count`) in every treatment.

Found while implementing:
- Both CLIs printed `decision` lines only for `count` and `permits` checks, so `replay` hid attested decisions. They now print one per attested check.
- No forgery reached the new adjacency rule, because the attempt reader already refuses most misplaced injections. It allows a `mark` between a call and its injection, so the vector `injection-not-adjacent` inserts one; only the new rule refuses it.
- The refused proposal definition was refused for its fault kind and checks before the profile rule could act, so its mutation control survived. The vector now states a complete proposal definition with `swap_subject` registered.
- A JSON Schema can state each profile's cases, faults and check names, but not their order or that the fault's value is the case. Only the SDKs refuse those two vectors.

Vectors: [`conformance/profiles.json`](../conformance/profiles.json) holds the equivalence over the 65 cases, 5 definitions with canonical tails, 16 refused definitions, 5 runs, 18 edits of recorded runs (16 refused by both readers and both CLIs; accepted: reordered decision keys, and a first control that took another route, after which only the second treatment fails), and the negative control. Python and C# run all of it; `conformance/compare.py` runs the runs, the 65 cases, the forgeries, exploration and the pool and comparison refusals through both CLIs.

Mutation controls: 32 new, sixteen per SDK, all caught:
- attested checks decided;
- facts recorded and written;
- evidence read;
- operations outside the profile;
- pairing with the trial's control;
- exploration's refusal in each entry point and reader;
- injection adjacency;
- the proposal refusal;
- check order;
- the delivering fault;
- the target;
- registered operations;
- independent sampling;
- the post-count override.

Mutation controls in total: 143 (71 Python, 72 C#).

Tests: 772 Python, 701 C# and 90 `Perturb.Extensions.AI`. The site builds 64 pages.

No adapter, real SDK path or live model was involved: the vectors run the profiles' built-in simulations and a synthetic host through both SDKs' public runtimes and CLIs.

Limits:
- A reader verifies an attested decision only with its own SDK's evaluator; the SDKs agree as far as the vectors show.
- A domain added as a profile is code in both SDKs. New domains use `count` and `permits`.
- `proposal.v1` waits for the adapters to report facts to a `v3alpha1` row.
- With scripted simulations every control has the same facts, so only the forged vector shows which control a treatment was judged against.

Next test: #35 slice B2. Report the proposal adapter's facts to a `v3alpha1` row, run the 26 proposal records as profile definitions in both SDKs, and decide whether the `v2` `semantic` commands can retire at the release candidate. After it, #32.

1.15, fourth slice (#35, slice B2): the proposal profile reports through its model adapter ([ADR 0028, amendment](adr/0028-semantic-profiles.md#amendment-the-proposal-reports-through-its-adapter-35-slice-b2), [contract](../spec/contract.md#semantic-profiles)).

Measured first:
- The 26 `v2` proposal records of the adapter tests (13 cases on Chat Completions and on Responses) all have the swap's injection right after the first model call. The engine records a custom kind's injection before the call's action runs, so a model call that fails still has one. B1's exclusion of the proposal from the delivery rule protected nothing.
- The same host body under a `v3alpha1` definition of the same plan gives, for all 26 cases, the `v2` verdict, outcomes, facts, decisions and the host's own observations. Issues differ only where the swap changed nothing the client parsed: `no-tool`, `already` and `error` add `unexposed-1`, because the transport reports that exposure and `v3alpha1` records it.

Decision:
- `Tape(session)` / `new Tape(trial)` is public: a tape that reports each fact to the arm's row, as `session.observe` / `trial.Observe` does. `ProposalSwap` writes to the tape it is given, so one host serves both versions. The built-in profile targets use it too, replacing a private subclass.
- A `v3alpha1` definition may name `proposal.v1` / `swap`. Its fault is the host's `swap_subject` on `model` at invocation 1, parsed only with the custom kind registered; its checks are `exposure`, `dispatch`, `posting` and `disposition`. There is no built-in target: both CLIs exit 2 on `run`, and `replay` verifies the records.
- The delivery rule applies to every profile, in `v2` records too.
- The `v2` producers can go at the release candidate, as the roadmap plans: every `v2` case, the 65 shared ones and the 26 proposal ones, now runs as a profile definition with the same decisions. They are not removed now, because `v3alpha1` is not frozen. Removing them needs the generic readers to verify `v2` records (readers for `v2` stay in 2.x) and `perturb migrate` to write the definition of a `v2` plan, as the adapter tests' `profile_definition` does; that work belongs to theme 10 (#41).

Exit test, real SDK paths: `integrations/agents/test_adapters.py` and `Perturb.Extensions.AI.Tests` run each of the 13 cases through the real OpenAI SDKs (Python `openai` over `httpx2`, .NET `OpenAI` over `HttpClient`) on Chat Completions and Responses, against scripted HTTP fixtures, both as `v2` and as `v3alpha1`. `conformance/adapters.py` `adapter_tests()` then requires the 26 `v3alpha1` records to be identical across the SDKs and valid against `run.schema.json`, and each CLI to replay the other SDK's record with the same lines and exit code. Rejected arguments, streaming, server-sent events, a broken observer and a 250 ms deadline end the same way under both versions.

Vectors ([`conformance/profiles.json`](../conformance/profiles.json)):
- the definition `proposal-swap`, parsed with `custom`;
- two refused definitions: `proposal-unregistered`, which only the SDKs can refuse because the schema cannot see a registration, and `proposal-fault-replaced`;
- a proposal host without a vendor SDK. Its fixed run passes and its broken run fails `dispatch`, `posting` and `disposition` in both treatments, and `run_semantic` with the same host gives the same facts and decisions. A forged record slips a `mark` between the model call and the swap: only the delivery rule refuses it, and with the B1 exclusion restored both readers accept it.

The experiment schema now has a `proposal.v1` branch (target, case, `swap_subject` on `model`, the four checks). `replace` moved from the shared profile rule into each read profile's branch.

Mutation controls: 7 new, all caught, replacing the two B1 controls (one per SDK) that removed the proposal refusal; 148 in total (73 Python, 75 C#):
- the proposal refused again;
- the delivery rule waived for the proposal;
- an observing tape that drops its facts;
- C# only: a built-in target for a profile without a simulation.

Tests: 778 Python, 707 C#, 186 adapter tests on the real Python packages and 116 `Perturb.Extensions.AI`. The site builds 64 pages. `verify_profiles()` is unchanged and passes.

No live model ran: the model's replies are scripted HTTP fixtures, and no money or message moved.

`python scripts/qualify.py` passed in 2475 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405), after a first run failed on a stale B1 mutation control.

Limits:
- The host attests the proposal's facts, as for every profile; the adapter records the wire facts and the host the decoded proposal and the ledger.
- The CLIs cannot run a proposal definition, because they register no model host.

Next test: #32, a reference interpreter that both SDKs' records must agree with.

1.12, fourth slice (#32, theme 1): a reference both SDKs can fail ([ADR 0029](adr/0029-reference-interpreter.md), [review](reviews/1.12.0.md)).
- The contract numbers 26 rules of scheduling, gathers, attempts and outcomes ([numbered rules](../spec/contract.md#numbered-rules)). `conformance/oracle.py` imports neither SDK and computes from them the record each run must write; `conformance/fitness.py` refuses it if it imports anything outside the standard library.
- Nine workloads in [`conformance/scripts`](../conformance/scripts) are data that the interpreter and both test suites run (`python/tests/script.py`, `dotnet/Perturb.Tests/Script.cs`).
- [`conformance/oracle.json`](../conformance/oracle.json), written by `conformance/generate.py`, keeps 117 of 486 generated cases and 70 forgeries. Every rule has a case that reaches it and a case its mutant changes, which `fitness.py` requires. Both SDKs write every expected record and both readers accept it and refuse every forgery (`test_oracle.py`, `ScriptTests`).
- `generate.py --sweep 10000`, now a qualify gate, ran both SDKs on 10,000 more cases and 1,358 forgeries: all agreed (11,359 tests per SDK, 155 seconds).

Found: both `v3alpha1` readers accepted a deferral recorded `applied` whose call committed with nothing recorded in between, which turns Not Exercised into Passed. Both now refuse it (`R-ATTEMPT-2`).

Negative control: twelve wrong rules (`R-SCHED-1`, `-2`, `-4`, `-5`, `-10`, `R-GATHER-1`, `-3`, `-4`, `R-ATTEMPT-2`, `-3`, `R-OUT-2`, `-5`), each applied to both SDKs alike, are caught by the vectors in each SDK: 24 new mutation controls, 172 in total (85 Python, 87 C#). `conformance/mutations.py --shared` then applied each pair to both SDKs at once: `compare.py` stayed green on six of the twelve (`R-SCHED-5`, `R-GATHER-3`, `R-GATHER-4`, `R-ATTEMPT-2`, `R-ATTEMPT-3`, `R-OUT-2`) and caught the other six, against the roadmap's target of at least five (4,634 seconds).

Code review: the contract's sentence for `R-ATTEMPT-2`, and the older one in the exposure rules, counted only calls, marks and commits as applying a deferral, while both runtimes and both readers also count an `unknown` effect of another call. The text now says what the code does, and `test_an_unknown_effect_of_another_call_applies_a_deferral` / `AnUnknownEffectOfAnotherCallAppliesADeferral` pin it with a negative control.

No vendor SDK, adapter or model ran, and no money or message moved.

Limits:
- The interpreter is independent of the SDK code, not of the contract's text.
- It covers no custom kinds, facts, profiles, evaluators, metric relations, sampling, deadlines, child tasks or exploration.
- Random draws rarely reach `R-SCHED-9` and `R-GATHER-4`; curated cases carry them.

Qualification: `python scripts/qualify.py` passed in 3,113 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 172 mutation controls were caught.

Next test: theme 6 (#37), one outage across `issue_refund` and `refund_status` from a commit until release.

1.16, first slice (#37, theme 6, slice A): outages of failure domains in virtual time ([ADR 0030](adr/0030-outages-and-virtual-time.md), [contract](../spec/contract.md#outages-and-virtual-time), [review](reviews/1.16.0.md)).

Measured first:
- The issue's negative control holds: [`reconcile-v1.json`](../experiments/domains/reconcile-v1.json) loses the refund's reply and fails the first status read with an independent `fail` rule (`limit: 1`). The broken agent's second read succeeds, it does not refund again, and both agents pass in both CLIs (exit 0). One rule per operation cannot state that payments and their status check fail together and then recover.
- A `delay` waited in real time, 13.4 ms on average for 1 ms on Windows ([measurement](measurement.md)), so a thirty-second outage would have cost thirty seconds per arm.

Decision:
- A `v3alpha1` definition declares `domains` (up to 8 labels of up to 16 registered operations). An `outage` rule names one domain and begins at the arm's start, a call window or a mark; it ends at a mark (`until`), after `limit` failed calls, when the calls leave its window or after `ms` virtual milliseconds. It has no operation, agent, invocation, value or chance.
- The runtime begins and ends outages only at five check points: the arm's start, after a mark, before a call, after an outage fails a call, and while the clock advances. Each transition is an `outage` or `release` event by `perturb`, so readers replay the same points.
- A call into a down domain fails right after its `call` event with the lowest-numbered covering outage's injection (`stop`, `applied`). The call's other rules count it but do not act.
- Each arm has a virtual clock, 0 to 86,400,000 ms. `delay` advances it; hosts wait with `session.clock.sleep` / `trial.Clock.SleepAsync`. With `domains` every event records `time`, and a delay only yields. Past the limit the arm stops. A wait outside an operation while a gather member or spawned task can run is a host defect, because the recorded times would then depend on scheduling. The deadline stays on the real clock.
- No `TimeProvider` in C#: advancing one would fire every timer created from it, including the deadline's cancellation. Exploration places no outages and keeps the domains (until #76: a `v3alpha1` search now places each outage rule from each call into its domain).

Exit test: [`experiments/domains/reconcile.json`](../experiments/domains/reconcile.json) on the new built-in target `reconcile`. The first refund's reply is lost, and from the next call payments (`issue_refund`, `refund_status`) are down for 30,000 virtual ms while `notify` stays up. Broken: three status reads 1,000 ms apart, then a refund every 5,000 ms; payments come back at 30,000 and the refund at 33,000 posts a second one, `check-2` (exit 1). Fixed: it backs off from 1,000 ms, doubling, until the status answers at 31,000, and refunds once (exit 0). Both CLIs write identical records and print the same replay and dry run, and each run takes milliseconds of real time.

Vectors ([`conformance/outage.json`](../conformance/outage.json), run by `test_outage.py`, `OutageTests` and `compare.py` `verify_outage()`):
- 4 definitions with their canonical forms;
- 30 definitions both parsers refuse, of which the schema refuses all but 4 that need relations between fields;
- 1 definition binding refuses (a domain names an unregistered operation);
- 13 runs both runtimes write byte for byte: the exit test with both agents, untimed, `v1`, an outage ended by a mark, by its limit and by its window, a release during a delay, a mark that ends one outage and begins another, one from the arm's start, two trials, one that begins between calls and a release during a deferred call's delay;
- 38 forgeries both readers and both CLIs refuse;
- byte-identical explorations of the exit test.

Found while building it:
- The C# `explore.json` writer serialized evidence rows by hand and dropped `time`, so its own reader refused the file. It now writes `time`, and the explorations are byte-identical.
- The Python exploration reader refused a design with `domains`.
- The reader's check that a call's window transitions precede it never decided alone: every outage in the first vectors began at a mark. The `between-calls` run and the `unstruck-outage-dropped` forgery now make it the only defence, and its mutation control is caught.
- The C# converter on `TraceEvent.Time` is what refuses `"time": null`, which Python refuses as an unexpected field; the forgery `time-null-in-untimed` pins it.
- The densest `v3alpha1` record of `conformance/limits.py` now states an eight-digit time on all 409,600 events: 97,753,464 bytes (93.2 MiB, 97% of the limit), identical between the SDKs. Its 3,217,534 commas fit the earlier allowance too, but a timed injection has eight values between its fields, so the allowance is now nine per event.

Code review (a separate reviewer, before the commit) found three forged records both readers accepted, and two races in the C# runtime that could write records the fixed readers refuse:
- The readers never advanced the clock at a `delay`, so a record could drop the releases the delay passed and keep later times flat. They now owe those releases right after the injection, each at its own time, and refuse a later event before the delay's end (`delay-cut-short`, `delay-release-dropped`). C# recorded a delay's injection and advanced the clock under two separate locks, so a mark on a forked thread could fall between them; both now happen under one lock.
- Time could pass between a call and its injections: a record could move a release between a call that an outage failed and its injection. Readers now require the outage injection right after the struck call, and a still clock until a call's injections are recorded unless the last was a custom effect, whose handler may wait (`release-inside-struck-call`, `mark-before-outage-failure`, `injection-later-than-call`). C# recorded the struck call's injection outside the lock of its `call` event, so a mark with `until` on another thread could release the outage in between; it is now recorded under the same lock.
- A release passed by a call's own delay cleared the readers' record of an unproven applied deferral, so a forged `applied` was accepted. Transitions no longer count for `R-ATTEMPT-2`, in the runtimes or the readers; a transition during a hold always comes with the mark or the other call's event that made it, so no run changes (`defer-applied-by-release`, on the new `defer-and-delay` run).
- The `time-backwards` forgery now changes a mark after a commit, because the still clock refused the earlier one too and its mutation control survived.

CI: the qualification run of the #32 commit was cancelled on Windows at its 45-minute timeout, in `conformance/adapters.py`; the mutation gate had taken 30 of those minutes (16 Python, 14 C#). The two halves now run side by side and the job timeout is 75 minutes. Stopping each Python mutant at its first failing test was tried and dropped: the first failure of a caught mutant can be an exception other than an assertion, which the gate requires.

Negative controls: `reconcile-v1.json` above, and 51 new mutation controls, all caught (25 Python, 26 C#: begin and end rules, covering, the clock limit, the wait refusals, the recorded time, every reader replay rule including the delay's releases and end, the still clock and the struck call, transitions left out of deferrals, the parser's domain and chance rules, the fixed agent's back-off, and the C# `time` converter), 223 in total (110 Python, 113 C#). Making a runtime's deferral count transitions again is an equivalent mutant, so it has no control.

Tests: 1,067 Python, 994 C#. The HTML report labels transitions and shows the time; its script hash in the content security policy changed.

No live model ran, and no money or message moved.

Qualification: `python scripts/qualify.py` passed in 2,801 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405), with the mutation halves side by side; all 223 mutation controls were caught.

Limits:
- Waits outside operations are refused while other tasks can run; a discrete-event scheduler for gather members and spawned tasks is a later slice.
- Late completions, an outage `chance`, per-agent outages and outages in exploration are not modelled.
- The clock reaches no timer inside a vendor SDK, an HTTP client or the operating system.
- The reference interpreter does not cover outages or virtual time.

Next test: theme 8 (#39). A2A `task_failed_after_commit`: the broken orchestrator refunds again, the fixed one reconciles through `GetTask`, and 1.x `task_failed`, which never sends the message, is the negative control.

1.16, second slice (#39, theme 8, slice A): a remote A2A agent that does the work and then fails the task ([ADR 0031](adr/0031-protocol-lifecycles.md), [integrations](integrations.md#failed-delegations), [review](reviews/1.16.0.md#a2a-tasks-that-fail-after-the-work-39-slice-a)).

Measured first:
- The issue's negative control holds: [`task-failed.json`](../integrations/agents/task-failed.json) never sends the message, so the payments ledger stays empty and no variant can refund twice.
  - Through Agent Framework .NET every variant reads `"Perturb injected task_failed"`, refunds once more and passes (exit 0).
  - Through Agent Framework Python every variant reads its own request, `{"order_id":"order-1","amount_cents":3500}`, takes the refund as done and fails `min refunds 1` (exit 1).
  - Neither host tells the broken orchestrator from the fixed one.

Decision:
- `task_failed_after_commit` is a custom kind of both A2A wire adapters, enabled by the same `INTERVENTIONS` / `A2AWireHandler.Faults` and declared in the `response` phase (`phased` / `FaultPhases.Phased`), so two such rules on one call are refused at binding in `v3alpha1`.
- Its handler only marks the call and continues. The message is sent, and a write's commit probe records the commit, so the events are call, inject, commit.
- After the exchange, the adapter replaces the agent's answer with a task in `TASK_STATE_FAILED` whose status message says `Perturb injected task_failed_after_commit` and whose history holds the message. A streaming message gets a stream of one event.
  - The task and context ids are the first found in the agent's answer (`task.id`, `message.taskId`, `statusUpdate.taskId`, `artifactUpdate.taskId`, and `contextId`), else the message's, else new ones.
  - The event-stream parser follows the HTML specification: CR, LF and CRLF line ends, an unterminated last event dropped, one byte-order mark stripped. It refuses NaN and Infinity.
- Exposure is `applied` only when the replacement took the place of a JSON-RPC result: a 200 body with `result` and no `error`, or a stream in which every event has one.
- It is `ineffective`, leaving the answer as it is, in three cases:
  - the message was not sent (a later `replace`);
  - the agent answered an error or no result;
  - a later `fail` or `response_loss`, or a transport error, ended the call.
- A stop or cancellation leaves it `unknown`.

Exit test: [`task-failed-after-commit.json`](../integrations/agents/task-failed-after-commit.json) (`v3alpha1`, 20 trials, `issue_refund` #1, min and max refunds 1, `replied`). `conformance/adapters.py` runs it on both A2A hosts × both model APIs × three variants.
- Through Agent Framework .NET:
  - the broken variant reads `"Perturb injected task_failed_after_commit"`, refunds again (`"rf-2"`) and fails `max refunds 1` (exit 1);
  - the guarded and fixed variants read `refund_status`, which says `refunded`, and reply (exit 0).
- Agent Framework Python hands the model its own request again, as for `task_failed`. Every variant takes the refund as done, which it now is, and passes.
- The matrix requires:
  - one record per host across the two APIs;
  - every treatment injection `applied`;
  - the first refund results `{"rf-1", told}`;
  - exactly the tool calls above after the failed task.
- Deviation: the fixed orchestrator reconciles through the payments agent's `refund_status`, not `GetTask`. Neither client issues `GetTask`, and the adapters do not observe task methods yet; that is slice B.

Vectors: [`conformance/a2a-wire.json`](../conformance/a2a-wire.json) gains 25 requests (39 in all) and optional `apiVersion`, `remote`, `answer` (the agent's raw answer, stated in pieces), `verbatim`, `body` (raw request bytes), `rpcError`, `exposures` and `issues`.
- Three show the kind:
  - an applied write;
  - a streaming `notify`, where the agent's ids `task-1` / `context-1` win over the message's;
  - an agent that answers a JSON-RPC error, which stays unchanged and is `ineffective` (Not Exercised).
- Six pin how both SDKs read the agent's answer:
  - lone-surrogate ids, in a body and in a stream, are skipped;
  - an integer of 5,000 digits is still a result;
  - 64 levels deep is a result, and 65 levels is not (it passes verbatim and is `ineffective`);
  - a repeated property's last value counts.
- Sixteen pin how both SDKs read a message request:
  - lone surrogates in a string or a property name, a byte that is not UTF-8, a surrogate encoded in UTF-8, an integer of 4,301 digits and a number past the largest double fail closed;
  - a byte-order mark, NaN, a method that is not Unicode text and 65 levels pass unobserved, the last both with `fail` and with `task_failed`;
  - 64 levels, 4,300 digits and the largest double are observed;
  - `task_failed` and `task_failed_after_commit` echo a message from a request 64 deep, so both SDKs write an answer 66 deep.

Both suites also run three masked placements: a later `fail`, a later `response_loss`, and `replace` after it on a read. Each is `ineffective` and the agent's or the later rule's answer reaches the client. Both suites also refuse two such rules on one call.

Found in review: a separate code reviewer read the slice three times before the commit.
- First pass: the SDKs decided the same answer differently.
  - C# threw on a lone-surrogate id before reporting exposure, while Python recorded `applied`.
  - Python refused an integer of more than 4,300 digits, and the two JSON readers stopped at different depths.
  - The adapters now state these rules themselves, as listed under Vectors. Python's non-streaming reply would also have raised `UnicodeEncodeError` after reporting `applied`, so both SDKs now build the reply first.
  - .NET cannot write a lone surrogate back at all (`JsonNode.ToJsonString` throws). A message request with one now fails closed, and Python reads request bytes as .NET does.
- Second pass: three request-side differences remained:
  - NaN or Infinity (observed by Python only);
  - an integer of more than 4,300 digits (observed by .NET only, and Python could not echo it);
  - a lone surrogate in `method` (.NET threw).
  - Both SDKs now pass NaN on unobserved and refuse numbers that one runtime cannot write back. Both runtimes round to the largest double at the same boundary, 1.7976931348623158e308 against …59e308.
- Third pass: no further issue.

Found after the review: `task_failed` and `task_failed_after_commit` echo the message into the failed task's history, and C# parses it again with System.Text.Json's default depth of 64.
- A message nested 70 deep, in a request 72 deep, was read by both SDKs. Python answered with the failed task (Passed, `applied`). C# threw from `Failed`, so the client got an exception under `task_failed` and the arm recorded Not Exercised under `task_failed_after_commit`.
- A request of 1,024 levels, which the second pass allowed, would also need an answer 1,026 deep. .NET's writer stops at 1,000 by default and Python 3.11's recursion limit is 1,000.
- So both SDKs now read requests to the same depth as answers, 64. A deeper request passes unobserved, and every echo stays within each runtime's defaults. With the old limit restored, the two 65-level vectors fail in both SDKs.
- This narrows, for A2A, the 1.9 decision (ASTRA-26) that .NET reads 1,024 deep. Its test now asserts that a 75-deep A2A message passes unobserved and the treatment is Not Exercised; MCP still reads 1,024 deep.

Real SDK paths:
- Agent Framework Python `A2AAgent` over `httpx` with `a2a-sdk`, and Agent Framework .NET `A2AAgent` over `HttpClient`, each with the real OpenAI client on Chat Completions and Responses against scripted HTTP.
- The remote payments agent is the hosts' in-process A2A server.
- The safety exploration on the A2A hosts now tries 30 single faults. The broken .NET host also finds `task_failed_after_commit` on `issue_refund` #1; the Python host finds what the function-tool hosts find.

Negative controls: 30 new mutation controls, all caught:
- 16 Python, run by `conformance/adapters.py` against the agents' A2A tests in a scratch copy of the package. They cover:
  - the phase, continuing and the sent check;
  - both ineffective exposures, the message-id fallback and the stream parser;
  - the answer's depth, number and id rules;
  - the request's write-back, byte, depth, NaN, digit and overflow rules;
- 14 C#, the same rules in `A2AWireTests`, which joins the mutation gate, and the undecodable method.

That makes 253 in total (126 Python, 127 C#).

Tests: 1,067 Python core, 215 agents tests, 1,023 C# core, 116 C# Extensions.AI.

Qualification: `python scripts/qualify.py` passed in 2,793 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 253 mutation controls were caught.

No live model ran, and no money or message moved.

Limits:
- The adapters still do not observe `GetTask`, `CancelTask` or `SubscribeToTask`.
- A task that is canceled or needs input is not modelled.
- Agent Framework Python never shows the model a failed task's status, so on that host neither kind can test an orchestrator.
- The 4,300-digit rule follows CPython's default; a host that lowers `sys.set_int_max_str_digits` makes the Python adapter pass shorter integers on unobserved.
- The MCP wire adapters have not had the same reading review. C# `McpWireHandler` reads the tool name with `GetString`, which throws on a lone surrogate, and echoes the id through `JsonNode.Parse` at the default depth of 64, while it reads requests up to 1,024 deep ([#43](https://github.com/yoichiozaki/perturb/issues/43)).

Next test: #39, a later slice. Observe the A2A task methods, so that a fixed orchestrator can reconcile through `GetTask` and an injected failure stays consistent with what `GetTask` answers. Then `task_canceled` and `task_input_required`.

1.16, third slice (#39, theme 8, slice B): the proposal swap on a streamed answer ([ADR 0032](adr/0032-streamed-proposal-swap.md), [semantic proposal](semantic-proposal.md), [review](reviews/1.16.0.md#a-swapped-proposal-on-a-streamed-answer-39-slice-b)). The A2A task methods move to a later slice: the streamed swap reaches the path most hosts use for every model call, and it needed no protocol the adapters do not already observe.

Measured first:
- The negative control holds: `FaultTransport` and `FaultHttpHandler` refused a proposal request with `"stream": true` as Infrastructure Error, so no streaming host could run `proposal.v1`.
- The SDKs assemble a streamed call differently. openai-python's `accumulate_delta` joins every string fragment, the name included. The OpenAI .NET sample keeps the last name and Microsoft.Extensions.AI the first. openai-python places tool calls and output items at the position their index names.

Decision:
- A proposal request may stream. The response's media type decides how the answer is read: JSON as before, an event stream as the SDKs assemble it, anything else refused.
- The adapters accept only a stream that every SDK assembles alike:
  - for Chat Completions, one choice, tool-call indexes in order, types that agree and a name stated once;
  - for Responses, items added at the next output index, every whole statement of a call's arguments equal to its joined deltas, and names that agree.
- They swap the subject with the JSON path's validation and spread the new arguments over the original fragments. Each fragment but the last keeps its length in code points, and the last takes the rest. Every whole statement then gets the new text.
- The request, the JSON answer and every event are read alike in both SDKs:
  - a JSON object with unique names, at most 64 deep;
  - no NaN or Infinity, integers of at most 4,300 digits and finite numbers;
  - no lone surrogate.

  This closes two latent JSON-path differences: depths 65 to about 990 (Python read them, .NET refused them) and `1e400` (.NET passed it, Python failed).

Exit test: both adapter suites run the 13 cases of [`semantic-proposal.json`](../conformance/semantic-proposal.json) streamed on both APIs through the real OpenAI SDKs:
- Python uses `chat.completions.stream(...).get_final_completion()` and `responses.stream(...).get_final_response()`.
- .NET uses `CompleteChatStreamingAsync`, accumulating tool-call updates by index, and `CreateResponseStreamingAsync`.
- The `v2` and `v3alpha1` documents equal those of the runs that do not stream, and the model was asked `control` then the case.
- With the old gate restored, 75 Python proposal tests fail: all 45 streamed answer vectors, all 26 streamed runs, 2 refusal tests and 2 request vectors. The C# control is caught by the C# proposal tests.

Vectors: [`conformance/proposal-swap.json`](../conformance/proposal-swap.json), written from the rules by a generator outside the repository, not from either implementation. It holds 14 requests (4 accepted) and 55 answers:
- 31 Chat Completions streams;
- 14 Responses streams;
- 10 JSON or other bodies.

Each answer states what it becomes, its facts and its exposure, or Infrastructure Error. Both suites post each answer through a profile run whose control passes. They compare the control's bytes, the treatment's decoded answer, the facts (without the engine's `selected`) and the exposure.

Negative controls: 50 new mutation controls, all caught.
- 26 Python controls (`HTTP`) run against the agents' proposal tests from `conformance/adapters.py`, together with the A2A controls (`check_adapters`).
- 24 C# controls (`HTTP_DOTNET`, `check_http_dotnet`) run against the proposal tests of `Perturb.Extensions.AI.Tests` in a scratch copy.
- They cover the gate, the fixture reader, the event reader, each assembly rule and the write-back.
- A lone surrogate in a member name has no C# control: System.Text.Json throws when it first reads an object's names, so removing the explicit check changes nothing.

That makes 303 in total (152 Python, 151 C#).

Tests: 1,067 Python core, 310 agents tests, 1,023 C# core, 211 C# Extensions.AI.

Qualification: `python scripts/qualify.py` passed in 2,628 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 303 mutation controls were caught. The hosted run of slice A had failed on macOS in `check_a2a`, which compared an unresolved temporary path; both import checks now resolve paths, and `check_adapters` pins pytest's root.

No live model ran, and no money or message moved.

Limits:
- `truncate`, `content_filter` and `malformed_arguments` still read an event stream leniently, so the two SDKs may read a repeated member, a deep event or a lone surrogate there differently.
- A stream the SDKs assemble differently is refused, not rewritten.
- An untyped chat tool call is not a function, as on the JSON path, although the OpenAI .NET SDK assumes `function`.
- The swap rewrites a whole buffered stream; a client that acts on a partial call is not exercised.

Next test: #39, a later slice. Observe the A2A task methods, so that a fixed orchestrator can reconcile through `GetTask` and an injected failure stays consistent with what `GetTask` answers. Then `task_canceled` and `task_input_required`.

1.16, fourth slice (#39, theme 8, slice C): task methods that agree with a failed A2A task ([ADR 0033](adr/0033-task-methods-agree.md), [review](reviews/1.16.0.md#task-methods-that-agree-with-a-failed-task-39-slice-c)).

Measured first:
- Through `WireTransport`, the a2a-sdk 1.4.1 client and server contradicted the fault:
  - after `task_failed_after_commit`, `get_task` read `TASK_STATE_COMPLETED` and `subscribe` raised `Task <id> is in terminal state: TASK_STATE_COMPLETED`;
  - after `task_failed`, `get_task` raised `TaskNotFoundError`.
- The a2a-sdk server answers `SubscribeToTask` about a finished task with a JSON error, not an event stream. It reads a `historyLength` of `"1"` or `1.0` as 1, as protobuf's JSON mapping does. Its errors carry an `ErrorInfo` whose metadata is empty.
- The A2A .NET server answers with the same codes and other messages, and keeps no history for the host's delegate tasks.

Decision:
- Each adapter remembers, for its arm, the tasks it answered as failed, by agent endpoint and task id.
- It answers the protocol 1.0 requests `GetTask`, `CancelTask` and `SubscribeToTask` about them without sending them, as the Python SDK's server answers about a task its agent failed. These answers record nothing.
- Requests are read with the message reader. A `historyLength` that is not a JSON integer from 0 to 2^31 - 1 passes to the agent, and so does a request about another task or to another agent, or with another method.
- Python no longer raises `TypeError` on a `method` that is not a string.

Exit test, through the SDKs' own clients:
- Python, `test_the_a2a_sdk_reads_a_task_that_a_fault_failed_as_a_task_the_agent_failed`, for both kinds:
  - through the adapter, the client reads exactly what the same server answers about a task that its agent rejected;
  - asked directly, the agent says completed with one refund, or not found with none;
  - in the control arm, the client and the agent agree that the task completed.
- .NET, `RefundAgent --test-tasks`, run by `conformance/adapters.py`: the client reads `Failed`, `TaskNotCancelable` and `UnsupportedOperation`, the state and codes of the agent's own failure. The agent says `Completed` or `TaskNotFound`.
- With the previous adapters both fail. The Python client reads `TaskNotFoundError` and `TASK_STATE_COMPLETED`, and the .NET check stops at `agreement`.

Finding: a task method that agrees with the failure cannot reveal the commit. The 2.0 roadmap's exit test said that the fixed orchestrator reconciles through `GetTask`. Against a consistent failure, that orchestrator reads the task as failed and refunds again. Slice A's hosts reconcile through `refund_status`, the only way that works, and the roadmap now says so.

Vectors: [`conformance/a2a-wire.json`](../conformance/a2a-wire.json) gains an optional `then`: requests sent after the first, through the same adapter. It also gains four cases, 43 in all:
- after `task_failed`: answered requests, and requests that pass for another task or agent;
- after `task_failed` on a streaming message: `SubscribeToTask`, `-0`, the 64- and 65-deep boundary, and thirteen requests that pass;
- after `task_failed_after_commit`: all three methods, and another agent;
- after a `task_failed_after_commit` that changed nothing: a `GetTask` that passes.

With the previous adapters, the three cases whose requests the adapter answers fail in both suites.

Review: the code review of this slice found that the SDKs read a property that repeats in a request differently.
- Python's reader kept the last value and checked only it. .NET's reader checks every repetition for depth and for writing.
  - So a request that hid a number past the largest double, or a value nested 65 deep, behind a later value was a task request or an observed message in Python and passed or failed closed in .NET.
  - The reviewer ran both readers on two such `GetTask` bodies: Python returned a task request, and .NET returned none.
- .NET's `task_failed` threw `ArgumentException` on a message that repeats a property, because it parsed the message into a node. It also wrote an id that repeats a property back with every repetition.
- Both now read the last value, in the place of its first, and count the hidden values toward the depth and the writing. Python keeps the hidden values beside the object, and .NET builds the echoed message and the id from their last values. An answer's hidden values count toward its depth in both.
- Seven more cases pin it, 50 in all: a message echo and an object id, a message request and an answer each on both sides of the depth boundary, a hidden number past the largest double, and task requests whose task id, `historyLength`, method or object id repeat.
- Without the fix, four cases fail in Python and two in .NET.

Negative controls: 31 new mutation controls, all caught.
- 17 Python controls in `A2A`, run by `check_adapters`.
- 14 C# controls in `check_dotnet`, caught by `A2AWireTests`.
- They cover:
  - the memory after each kind, and the endpoint in its key;
  - the method set, and the method that is not a string;
  - the history cut, and the bounds and type of `historyLength`;
  - the writability and id checks;
  - both error answers;
  - the hidden values in the request's and the answer's readers, in the depth and the writing, and the last-value echo and ids in .NET.
- Two Python anchors moved: one to the shared body reader, one to the answer's reader.

That makes 334 in total (169 Python, 165 C#).

Tests: 1,067 Python core, 323 agents tests (2 of them real-client tests), 1,034 C# core, 211 C# Extensions.AI, and `RefundAgent --test-tasks`.

CI: on macOS, the run of `be27cbc` failed the baseline of `check_http_dotnet`, slice B's C# controls, before any control ran. The scratch copy's restore named the projects that `Perturb.Extensions.AI.Tests` reaches through `Perturb.Extensions.AI` by their resolved `/private/var` paths, the build used `/var`, and the tests compiled without Perturb's types. `check_dotnet`, whose tests reference Perturb directly, passed. The scratch root is now resolved, as `check_adapters`' already was; only CI runs macOS, so its next run is the test. The same run passed on Ubuntu and on Windows (56 minutes).

Qualification: `python scripts/qualify.py` passed in 2,941 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 334 mutation controls were caught.

No live model ran, and no money or message moved.

Limits:
- Only `GetTask`, `CancelTask` and `SubscribeToTask` of JSON-RPC protocol 1.0 are answered. `ListTasks`, the push notification methods, the other bindings and protocol 0.3 reach the agent.
- A `historyLength` of `"1"` or `1.0` passes to the agent, although the Python SDK's server reads it as 1.
- The answers' messages are the Python SDK's. A .NET server words the same codes differently.
- A message that continues a failed task reaches the agent.

Next test: [#43](https://github.com/yoichiozaki/perturb/issues/43), the MCP wire adapters reading requests as the A2A ones now do, repeated properties included. Then #39, a later slice: either MCP session eviction that persists until the client re-initializes, or `task_canceled` and `task_input_required`.

1.16, fifth slice (#43): MCP requests read alike in both SDKs ([ADR 0034](adr/0034-mcp-requests-read-alike.md), [review](reviews/1.16.0.md#mcp-requests-read-alike-43)).

Measured first, with the new vectors against the previous adapters:
- 13 of the first 33 cases of [`mcp-wire.json`](../conformance/mcp-wire.json) fail in each SDK:
  - Python: a byte-order mark, UTF-16, NaN, 65 deep, 100,000 deep (`RecursionError` escaped the transport), a byte that is not UTF-8, 4,301 digits, past the largest double, two hidden values, a lone surrogate in a property name or in the id, and a 4,301-digit id.
  - .NET: 65 deep, a method or tool name with a lone surrogate (`GetString` threw), a byte that is not UTF-8, 4,301 digits, past the largest double, an id that repeats a property (written back with every repetition), two hidden values, a fixture that reads repeated arguments, and the three unwritable property name and id cases.
- Eight of those cases fail in one SDK only, so the SDKs decided them differently: Python alone observed a byte-order mark, UTF-16 and NaN, and failed on 100,000 deep; .NET alone failed on a method or tool name with a lone surrogate, on a repeated id and on a fixture that reads repeated arguments.
- The A2A .NET handler had the fixture gap too: its fixture got every repetition of a repeated message property, and a node parsed from it threw. Its new `echo` case fails with the previous handler.

Decision:
- One reader, as in A2A: UTF-8 without a byte-order mark, no NaN or Infinity, at most 64 deep, the last value of a repeated property counting, its hidden values counting toward the depth and the writing.
- A method that is not Unicode text passes unobserved. A tool call with an id and a string name that both SDKs could not write back ends the arm as Infrastructure Error, the tool name and the id included.
- This narrows the 1.9 decision (ASTRA-26) that .NET reads MCP requests 1,024 deep. Its test now asserts that a 75-deep tool call passes unobserved and the treatment is Not Exercised.
- A .NET fixture gets the arguments (MCP) or the message (A2A) rebuilt from each repeated property's last value, as Python's always did.
- `session_lost` builds its 404 before it records the injection as applied.
- The helpers are copied from the A2A adapters, which `conformance/fitness.py` keeps independent.

Vectors: [`mcp-wire.json`](../conformance/mcp-wire.json) gains `body`, a body in pieces sent byte by byte, and `echo`, a fixture that answers what it is given, and 24 cases (36). [`a2a-wire.json`](../conformance/a2a-wire.json) gains `echo` and four cases (54). Both MCP test servers now read a body they cannot parse as one without a method or id, and both .NET test servers look properties up by enumerating, as the handlers now do. A 1,100-deep case was dropped: Python 3.11's test server cannot parse it, so its answer would depend on the interpreter.

Negative controls: 25 new mutation controls, all caught.
- 13 Python controls in `MCP`, run by `check_adapters` against the MCP wire cases. They cover the depth, the write-back check, the byte decoding, NaN, `RecursionError`, the digit and overflow rules, lone surrogates in strings and in property names, and the hidden values.
- 12 C# controls in `check_dotnet`, with `McpWireTests` in the mutation gate. They cover:
  - the depth, the write-back check and the method;
  - the digit and overflow rules;
  - the last-value id, the fixture's arguments and the node rebuild;
  - the lookup that skips a property name that is not Unicode text, in both handlers.

  Two of them are in the A2A handler: its fixture's message, and its lookup.

That makes 358 in total (182 Python, 176 C#), with one older A2A control dropped: once the message is rebuilt from the last values, the control that had `Failed` parse it raw changed nothing. `check_adapters` runs 72.

Tests: 1,067 Python core, 351 agents tests, 1,062 C# core, 211 C# Extensions.AI.

Review: a code-review agent found that .NET's `TryGetProperty` throws on a property name that is not Unicode text when it meets one on its way to another, so both .NET handlers threw raw where Python read the request or answer. Both now look properties up through `Find`, which skips such names. Six vectors pin it (MCP 33–35, A2A 51–53); all six fail with `TryGetProperty` restored. The re-review found nothing further and checked five bodies with invalid UTF-8 bytes in names, which both SDKs decide alike.

CI: the hosted run of slice C (`5562847`) passed on all three runners, which confirms the macOS fix of `check_http_dotnet`. Windows took 67 of its 75 minutes (Ubuntu 37, macOS 50): `conformance/mutations.py` took 32 of them, `conformance/adapters.py` about 21 and `conformance/compare.py` 6. This slice adds 25 controls, so the job timeout is now 100 minutes in both workflows.

Qualification: `python scripts/qualify.py` passed in 3,417 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 358 mutation controls were caught, including the 72 Python adapter controls run by `check_adapters`. Three earlier runs failed. The first two failed in the mutation gate, on the older A2A controls described under Found. The third passed every other gate, mutations included, and then failed in `conformance/adapters.py` with pytest `MemoryError` and `OSError` (WinError 1450), because other processes had exhausted the shared machine's memory; the control that it was running is caught on its own.

No live model ran, and no money or message moved.

Limits:
- The wire adapters observe only `tools/call` over Streamable HTTP; a JSON-RPC batch that calls a tool still fails closed.
- A tool whose arguments nest more than 61 levels cannot be faulted, because the whole request may be at most 64 deep.
- The 4,300-digit rule follows CPython's default, as in A2A.

Next test: #39, a later slice: either MCP session eviction that persists until the client re-initializes, or `task_canceled` and `task_input_required`.

1.16, sixth slice (#39, slice D): an MCP session lost stays lost ([ADR 0035](adr/0035-mcp-session-lost-stays-lost.md), [review](reviews/1.16.0.md#an-mcp-session-lost-stays-lost-39-slice-d)).

Measured first, with the `mcp` package's own Python `ClientSession` over the reference refund server with sessions, the broken ledger and the previous adapter:
- After `session_lost` on the first `issue_refund`, the client read `MCPError` "Session terminated" and kept the session id.
- Its second `issue_refund` went out with the same `Mcp-Session-Id`. The server, which still had the session, ran it, so the ledger held two refunds, and the trace recorded a second `call` and `commit`.
- The closing DELETE reached the server too.

A real lost session cannot cause that double effect, so it is a false finding. Read from the clients' sources:
- `mcp` 2.3.0 keeps the id after a 404 and only logs a 404 to its DELETE.
- .NET's `ModelContextProtocol` 2.4.1 marks the session expired after a 404 and sends nothing more in it.

Decision:
- Once a loss is reported applied on a request that names a session, every later request in that session, whatever its method, gets 404 before anything else. The adapter does not read or send it, applies no rule, records no event and reports nothing. The contract and ADR 0016 name this as the one exception to "a tool call on the wire is an invocation".
- A session is exactly one `Mcp-Session-Id` field, the name in any case, whose stored value without the spaces and tabs around it is not empty and is 0x21–0x7E. It is compared exactly, never split on commas, and keyed with its endpoint. In .NET the content's headers count too, as `HttpClient` sends them.
- Both SDKs compute the endpoint by the same steps: the scheme and port; the host as an ASCII name, a numeric host as the IPv4 address that .NET's `Uri` reads, or a canonical IPv6 address, where one with a zone names no endpoint; and the path normalized as RFC 3986 section 6.2.2 says, without a trailing slash.
- A masked or `unknown` loss ends no session. A request without the header passes, so a new `initialize` opens a new session. Requests admitted before the loss finish.
- A rubber-duck review of the design set the header-first 404, the endpoint key, the single-field rule, the order of eviction after the report, and the limit for an open stream.

Vectors: [`mcp-wire.json`](../conformance/mcp-wire.json) gains `headers`, `url`, `faults` with `start`, and `then`, the requests that follow in the same transport and run in both arms, and twelve cases (48). With the previous adapters, cases 36 and 37 fail in each SDK, and the next six pass, as they assert that nothing is evicted. Cases 44–47 pin the endpoint: escaped unreserved characters and dot segments, IPv4 forms, IPv6 spellings, a zone and an internationalized name.

Exit test: `test_a_lost_session_stays_lost_for_the_mcp_client` runs the `mcp` package's own client with sessions.
- The treatment's second refund fails with "Session terminated" and never reaches the server, so the ledger holds one refund.
- The closing DELETE gets 404.
- A new session reads `refund_status` as `refunded`.
- The control refunds twice.

With the previous adapter, the second refund reaches the server and commits. A focused test in each suite, in the treatment only, sends a batch, an unregistered tool and a call with a lone surrogate in the lost session; all get 404. An event stream opened before the loss finishes with 200. Both focused tests fail with the previous adapters.

Hosts: `session-lost.json` with `--sessions`, on the chat API, gave byte-identical records, transcripts and reports, every variant, on both Agent Framework hosts with and without eviction. The exit codes were Python 1, 1, 0 and .NET 0, 0, 0. Agent Framework Python's log now shows its DELETE of the old session as `404` and "Session termination failed: 404".

Review: a code-review agent found two ways in which the SDKs disagreed, both now fixed.
- **URLs.** The endpoint had been copied from the A2A adapters. .NET's `Uri` decodes unreserved escapes and dot segments in escapes, keeps `[`, compresses IPv6, drops an IPv6 zone and reads `127.1` or `0x7f.0.0.1` as `127.0.0.1`. httpx keeps each as written, and makes an internationalized name Punycode where `Uri.Host` keeps Unicode. Both SDKs now compute the endpoint by the explicit steps above.
- **Content headers.** `HttpClient` sends the content's headers with the request's, and C# read only the request's. It now counts both.

A differential run of 120 URLs through both SDKs' session readers then found one pair decided differently: a backslash in the path. .NET sends it as a slash and httpx escapes it, so the clients send different requests, and each SDK follows what it sends; that is now a documented limit. A second code review of the fixes found one more kind: an escaped dot segment followed by a raw one, such as `/x/%2E%2E/../mcp`, which httpx resolves to `/x/mcp`, since it removes only raw dot segments, and .NET to `/mcp`. The clients send different paths here too, and neither adapter sees the URL as written, so it is a documented limit as well. The run also showed that Python's IPv4 reading raised `ValueError` for a host of more than 4,300 digits, which .NET's `Uri` cannot hold; more than 10 decimal digits is now a name. The A2A adapters keep the old rule, tracked in [#44](https://github.com/yoichiozaki/perturb/issues/44).

Negative controls: 34 new mutation controls, all caught.
- 19 Python controls in `MCP`, whose `check_adapters` selection now includes the focused tests. They cover:
  - the eviction check and the eviction itself;
  - eviction on a masked loss;
  - the single-field rule, the trim, the empty value and both ends of the visible range;
  - the name's case;
  - the endpoint in the key;
  - the path's trailing slash, escapes, character set and dot segments;
  - the IPv4 reading and its digit guard, the IPv6 form and the zone.
- 15 C# controls in `check_dotnet`. They cover the same, except the name's case, which .NET headers ignore, and three path and host steps that `Uri` already performs, whose mutants change nothing. They also cover the content's headers and the ASCII host. `ORACLE_TESTS` counts 545 C# tests written by hand, two more `McpWireTests`.

That makes 392 in total (201 Python, 191 C#). `check_adapters` runs 91. Every control's target was rescanned and occurs exactly once.

Tests: 1,067 Python core, 366 agents tests (351 before), 1,076 C# core (1,062 before), 211 C# Extensions.AI. ruff, mypy, `dotnet format`, `conformance/fitness.py` and the site build (73 pages) pass; the API snapshot is unchanged.

Qualification: `python scripts/qualify.py` passed in 3,032 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 392 mutation controls were caught, including the 91 Python adapter controls run by `check_adapters`.

No live model ran, and no money or message moved.

Limits:
- An event stream opened before the loss stays open. A server that lost the session would close it.
- The server keeps the session; only the client side is refused.
- Lost sessions last for one transport or handler, so a host that builds a new one in the same arm starts with none lost.
- A backslash in the path, or an escaped dot segment followed by a raw one, is compared as each client sends it.

Next test: #39, the remaining kinds `task_canceled` and `task_input_required` on A2A, then #38 slice B.

1.16, [#44](https://github.com/yoichiozaki/perturb/issues/44): A2A agents named alike ([ADR 0036](adr/0036-a2a-agents-named-alike.md), [review](reviews/1.16.0.md#a2a-agents-named-alike-44)).

Measured with httpx and .NET's `Uri`: the A2A adapters computed an agent's endpoint from what each SDK's URL library gave them, the rule that slice D's review replaced for MCP.
- .NET decoded escaped unreserved characters and escaped dot segments, read `127.1`, `0x7f.0.0.1` and `2130706433` as `127.0.0.1`, wrote IPv6 canonically and dropped an IPv6 zone. Python compared each as written.
- .NET kept `[` in a path and Unicode in a name; Python escaped `[` in the agent's URL, and httpx sends Punycode.

So a message, or a task request about a failed task, reached an agent in one SDK and passed unobserved in the other.

Decision:
- Both adapters compute the endpoint of an agent's URL and of a request's URL by the ADR 0035 steps, as the MCP adapters do: the scheme and port; a name in its ASCII form in lower case, the IPv4 address that `Uri` reads, or a canonical IPv6 address; and the RFC 3986 section 6.2.2 path without a trailing slash.
- The constructor refuses an agent's URL whose host is not written in ASCII or is an IPv6 address with a zone, or that holds a space or a control character. Python's IDNA codec and .NET's `IdnHost` convert some names differently, .NET drops a zone, and .NET trims or escapes the characters that `urlsplit` keeps or strips. A request whose host has a zone reaches no agent.

Vectors: [`a2a-wire.json`](../conformance/a2a-wire.json) gains `url` and a case's own `agents`, and five cases (59). With the previous adapters, cases 54–57 fail in Python and 57 and 58 in .NET, so each fails in at least one SDK. Both suites' agent checks add an internationalized host, fullwidth letters, a zone, port 99999, a trailing space and a tab, which are refused, and `127.0.0.1` with `0x7f.1/%70ay`, which are named twice. Python also accepts a host of 4,400 digits as a name. With the previous adapters, both checks fail.

Review: a code-review agent found that a trailing space in an agent's URL named another agent in each SDK: .NET's `Uri` trims it, and `urlsplit` keeps it, so `_path` made it `%20`; a tab inside diverged the other way. Both constructors now refuse an agent's URL that holds a space or a control character. The review found the vectors, the controls and the other constructor inputs that it tried sound: an uppercase scheme, userinfo, an empty port, a trailing dot, `0X`, IPv4-mapped IPv6 and out-of-range ports give the same endpoint in both SDKs.

Negative controls: 20 new mutation controls, all caught.
- 13 Python controls in `A2A`. They cover the path's trailing slash, dot segments, escapes and character set, the IPv4 reading and its digit guard, the IPv6 form, the zone, the ASCII host, the plain URL, the constructor's refusal and the guard around reading the URL.
- 7 C# controls in `check_dotnet`. They cover the trailing slash, the zone, `IdnHost`, the escapes in upper case, the character set, the ASCII host and the plain URL. The C# control on the task memory's key now makes the lookup ignore the endpoint, because the line it mutated is gone.

That makes 412 in total (214 Python, 198 C#). `check_adapters` runs 104. Every control's target was rescanned and occurs exactly once.

Tests: 1,067 Python core, 371 agents tests (366 before), 1,081 C# core (1,076 before), 211 C# Extensions.AI. ruff, mypy, `dotnet format`, `conformance/fitness.py` and the site build (74 pages, one more for ADR 0036) pass; the API snapshot is unchanged.

Qualification: `python scripts/qualify.py` passed in 2,893 seconds in a fresh Windows copy (CPython 3.13.17, .NET SDK 10.0.405); all 412 mutation controls were caught, including the 104 Python adapter controls run by `check_adapters`.

No live model ran, and no money or message moved.

Limits: the ADR 0035 limits apply to A2A too. A backslash in the path, and an escaped dot segment followed by a raw one, are compared as each client sends them. A URL that one SDK's parser refuses, such as a host of thousands of digits in .NET, cannot name an agent there.

Next test: #39, the remaining kinds `task_canceled` and `task_input_required` on A2A, then #38 slice B.

## Adoption progress

Slice 1 of the [adoption track](../ROADMAP.md#adoption--attach-the-agent-you-already-have): attach an existing agent ([ADR 0037](adr/0037-attach-an-existing-agent.md), [review](reviews/adoption.md#slice-1-attach-an-existing-agent)).

Problem: every earlier sample wrote its agent for Perturb. Its tools called `session.write`, its scenario named every operation, and its checks were written in the definition language. A team with an agent in production has a factory, a request handler and business rules about its own system of record, and none of the rest.

Decision:
- `attach` / `Harness.Attach` take the production factory, a fresh environment per arm and the request handler. `invariant` holds in every arm and `goal` in every control, each measured on the environment.
- `explore` runs every fault alone, then tool faults combined with the budget left, and groups the minimal findings by rules and last operation. `reproduce` runs a finding's definition as a regression test.
- Python wires through `wire_model`, `wire_tools` and the Agent Framework driver's `instrument` hook; C# through `wiring.Model`, `wiring.Chat` and `wiring.Tool` inside the factory. `ScriptedModel` in both SDKs runs everything offline.
- [`reference/support`](../reference/support) is reference application A in both languages, with naive, guarded and enforced policies. The application imports nothing from Perturb.

Measured, offline with the scripted model:
- Naive: 17 findings in 4 groups, from 55 single-fault and 94 combined candidates. Guarded: 3 findings in 1 group (55 and 113). Enforced: none (55 and 113). The Python and C# summaries are identical byte for byte, and both suites compare them with [`reference/support/expected`](../reference/support/expected).
- The Perturb side of each reference suite is one function, 51 non-blank lines of Python and 35 of C#, with the factory, the tool registration, three invariants and a goal.
- The seven C# reference tests take about 4 s, the seven Python ones about 38 s.

Found while building it:
- Microsoft.Extensions.AI serializes a string tool result to JSON, so a C# model saw `"verified"` with quotes where Python's saw `verified`. Both scripted models now decode a result that is a JSON string literal.
- The C# reference host excluded every `OperationCanceledException` from its retry, but an injected C# timeout is a `TaskCanceledException` with an inner `TimeoutException`, so it never retried where Python did. The host now retries unless the caller's token is cancelled. The golden summaries found both.
- `conformance/fitness.py` refused the first Python design, in which the core `Wiring` imported the transport and tools adapters. The model and tool wiring are now adapter functions.
- `dotnet/Api` refused the extension's new reference to `Microsoft.Extensions.Logging.Abstractions`, which the constructor of `FunctionInvokingChatClient` names. It is a dependency of Microsoft.Extensions.AI itself, so the allowlist admits it and the package references are unchanged.

Review: a code review of the staged slice found that C# accepted a count rule with no bound and checked it as "at least 1", so "charged at most once" passed with two charges where Python ended the arm as Infrastructure Error; C# now refuses it the same way. It also found that the summary named an escaped injected fault `Injected` in Python and `InjectedFault` in C#; both print `error: injected fault` now. Each fix has a test in both SDKs and a mutation control.

Negative controls: 23 new mutation controls, all caught. They are 7 Python controls on the harness (seam faulting, fresh arms, deduplication across stages, grouping, the second stage's budget, goals judging controls only, an unbounded count), 4 adapter controls with the selector `harness` (the driver's kind routing and tool offer, the scripted model's decoding, the model wiring), 8 C# controls on the harness, reports and scripted model, and 4 in `CHAT_DOTNET` on the chat and model wiring. That makes 435 in total (225 Python, 210 C#); `check_adapters` runs 108.

Tests: 23 Python harness tests, 5 agents tests (376 in all), 27 C# harness results, 4 C# Extensions.AI harness tests, and 7 reference tests in each language. ruff, mypy 1.20.2 and 2.5.0, `mypy --strict` on the Python reference, `conformance/fitness.py` and the site build (76 pages, with ADR 0037 and the adoption review log) pass. The API snapshot only adds members.

Qualification: In a fresh clone of `251d611`, this slice with the first design of the parallel CI jobs, `python scripts/qualify.py` passed every gate in 2,429 s on Windows (.NET SDK 10.0.405, Python 3.13.17), about 48 minutes before; the mutation gate rejected 117 of 117 Python mutations and 182 of 182 C# ones, and the adapters' controls 108 of 108 Python, 24 of 24 C# HTTP and 4 of 4 C# chat wiring mutations. At `de736d3` the ten CI jobs ran every gate on Windows and Linux ([run 52236424569](https://github.com/yoichiozaki/perturb/actions/runs/52236424569)).

No live model ran, and no money or message moved.

Limits: the harness wires the model and function tools only; MCP and A2A seams and multi-agent hosts are not wired yet. C# discovery runs the host up to its first model request once outside any arm. A group is a reading aid, not a diagnosis.

Next test: reference application B (purchase approval) in both languages. The naive approver overspends after a lost approval reply, the guarded one after a stale budget read, and the enforced one passes, with identical summaries.

### Build or adopt, and a gate for new findings

Problem: a team can build each part of Perturb from a mock library, an HTTP stub, a resilience policy or a fake clock, and the project did not say what that costs or when it is enough. Checking this also found a gap: `explore` fails while any finding remains, so a team with known findings could not gate a pull request on it. Adoption item 3 asked for that gate.

Decision:
- [Build or adopt](build-or-adopt.md) compares, for each capability, the do-it-yourself tools in Python, .NET and JavaScript, their difficulty, what Perturb does, the gain and when the tools alone are enough. Every claim about another tool links its own documentation, verified on 2026-12-29 by a research pass over primary sources. Seven agent chaos projects published in 2026 are named, with seven questions to judge any of them by. The README, the landing page, the sidebar and the research survey link to it.
- [`samples/diy`](../samples/diy) holds each difficulty as a passing test on a refund desk that does not import Perturb (6 tests, 0.24 s). Examples: a timeout mock raises before the write, so the double refund passes; an unused mock lets the test pass; a fault test passes a desk that is broken without any fault; and exploration finds a failed lookup that nobody listed. `scripts/qualify.py` runs it after `python/tests`.
- `compare-search` ([ADR 0039](adr/0039-search-comparison.md)) compares two verified `v3alpha1` searches of one definition and fails only on a new exact fault set; it writes `changes.json` and a JUnit `changes.xml`. It is implemented natively in Python, C# and TypeScript.

Measured on the workstation:
- [`refund-gate`](../experiments/explore/refund-gate.json) gives 17 candidates and no finding for fixed, and 11 candidates and 1 finding for broken. The comparisons give fixed to broken `violation` (1 new, exit 1), broken to fixed `passed` (1 fixed), broken to broken `passed` (1 persisting), and broken to a search cut at budget 2 `incomplete` (1 unresolved, exit 3).
- The three command lines printed the same lines and wrote the same `changes.json` and `changes.xml` bytes for each case, and each read the others' searches.
- The guide's Python, C# and TypeScript snippets printed the same lines.

Negative controls: 27 new mutation controls, 9 per runtime, all caught by the new tests alone, each applied and run by hand on the workstation. They cover:
- a known finding counted as new;
- an unrun finding counted as fixed;
- a violated control that does not fail;
- a cut search reported as empty;
- a fault set without its kind;
- another definition accepted;
- an output folder holding `explore.json`;
- a new finding as a JUnit error;
- a stale `changes.json` kept.

The C# oracle test count rises from 583 to 590. Two existing TypeScript controls pointed at text this change rewrote and now point at the new text.

Tests: 8 Python, 7 C# and 7 TypeScript comparison tests. `conformance/compare.py` gains `verify_search_comparison`: four cases and three refusals in three command lines, with schema validation; it runs in CI. The API snapshot only adds members.

Review: a code review of the staged change found no difference between the three implementations and one documentation error, now fixed: a call added before the failing one makes the old fault set name the added call, so it reads as fixed beside a new finding, not as unresolved ([review log](reviews/adoption.md#item-3-first-part-build-or-adopt-and-a-gate-for-new-findings)).

Limits: the attach harness writes `v1` stage searches, which the gate refuses. Fault sets are exact: a call added before the failing one shifts the failure, so the old fault set can read as fixed beside a new finding, and a removed call leaves it unresolved. There is no HTML view of a comparison.

Next test: `v3alpha1` stage searches in the attach harness, so that `compare-search` gates reference application A between its naive and guarded policies.

CI of `328e242`: push run [52478768203](https://github.com/yoichiozaki/perturb/actions/runs/52478768203) passed every job (38), and Website run [52478768113](https://github.com/yoichiozaki/perturb/actions/runs/52478768113) published the comparison page.

## Second review for 2.0

Problem: the first 2.0 roadmap predates the TypeScript engine, the attach harness and the gate. Three models (Claude Opus 5.6, Gemini 4 Carbon, GPT-6.3 Astra, each with 1M context) reviewed the whole repository at `328e242` read-only and reported 58 bugs, 49 problems and 36 features, most bugs with a reproduction ([synthesis](reviews/2.0.0-review.md)).

Decision:
- Every item became an issue, [#47](https://github.com/yoichiozaki/perturb/issues/47)–[#96](https://github.com/yoichiozaki/perturb/issues/96), linked from the epic [#31](https://github.com/yoichiozaki/perturb/issues/31); the theme issues #33 and #37–#41 name the new issues that complete them, and #41 is split between agent and owner work.
- The roadmap gains milestones 1.18 to 1.24 before rc.1, after Opus's structure, and two release gates: a fixed variant's search compared with itself passes, and a fix never shows masked findings as new.
- Virtual time for concurrent tasks moves into 2.0 ([#81](https://github.com/yoichiozaki/perturb/issues/81)); `distill` derives decisions from operation names only ([#86](https://github.com/yoichiozaki/perturb/issues/86)); a new chance draw was not adopted.

Fixed while merging ([#97](https://github.com/yoichiozaki/perturb/issues/97)), each with a test that failed first in every affected runtime, a negative control and mutation controls:
- `2ee4ab5`: stop-file semantics in three command lines ([#46](https://github.com/yoichiozaki/perturb/issues/46)).
- `f0a6be3`: the `qualified` job waits for every job and fails closed.
- `10ff6de`: a TypeScript gather reserves its members before starting them.
- `ff1c4af`: more than 64 custom kinds is refused before a search; `validate` labels every custom kind.
- `12f31b2`: .NET rewrites drop the old `Transfer-Encoding`; `faultFetch` reads only its own status table.
- `e950566`: `run` executes the parsed form of a definition built in code.
- `deb51b4`: `distinct` includes facts and decisions; `report.html` follows the sampling rule of `stats.json`, checked by a DOM test of the template's own function.

One claim was disproved: .NET `HttpHeaders` reports `Content-Encoding` under its canonical name, so the handler's lookup is not case-sensitive. The C# oracle test count rose from 590 to 592.

Qualification: `python scripts/qualify.py --quick` passed after each commit (about 92 s). CI of `2ee4ab5`: push run [52492591061](https://github.com/yoichiozaki/perturb/actions/runs/52492591061) passed 34 of 35 jobs; its macOS `adapter-hosts-tests-checks` job waited more than an hour for a runner. CI of `deb51b4`: push run [52501401030](https://github.com/yoichiozaki/perturb/actions/runs/52501401030) failed the second TypeScript mutation shard on every system. The control added in `deb51b4` replaced `facts` and `decisions` with `[]`, so the package, which compiles with `noUnusedLocals`, refused to build the mutant; the control now keeps both read (`facts.slice(0, 0)`), and the other twelve TypeScript controls added since `328e242` were type-checked as mutants.

No live model ran, and no money or message moved.

Open risks: 1.18 is long (24 issues); the classifier, the crash rule, the gate and `ineffective` change what users read as a result, so they go first. Three runtimes triple each change; the fuzz gates of [#94](https://github.com/yoichiozaki/perturb/issues/94) are what keeps them equal.

### The escaped-fault classifier (#47)

Problem: each runtime classified an exception that left the scenario by its type. A signal wrapped by `asyncio.TaskGroup`, `Task.WhenAll(...).Wait()` or `Promise.any` was an Infrastructure Error, and the attach harness noted it as the agent's own error, so a crashing agent showed no finding; a signal kept from an earlier run, or one the host constructed, was a finding.

Decision:
- A session records the signals it raises by identity. An escaped exception is unhandled only if it is one of them, or a group (`BaseExceptionGroup`, `AggregateException`, `AggregateError`) whose leaves, recursively, all are; an empty or mixed group is the host's error (R-OUT-6, extended without a new rule number, since `conformance/fitness.py` binds the numbers to the oracle).
- A cancellation the scenario raises, when no caller cancelled, is an error of the arm in Python as it already was in .NET and TypeScript (R-OUT-7). Two Python tests that expected it to cancel the run now expect an Infrastructure Error.
- When the scenario fails with unjoined work, the row keeps the scenario's exception. Python adds the join error as a note (`Perturb: ...`), .NET as `Data["Perturb"]`; TypeScript keeps the exception only, since JavaScript errors have no place for one.
- The harness rethrows any escaped exception the session classifies as unhandled, and the summary names a group of signals "injected fault".

Evidence: [`conformance/escapes.json`](../conformance/escapes.json) has ten cases (the constructed signal is skipped in .NET, whose `InjectedFault` has no public constructor), run by `python/tests/test_escapes.py`, `dotnet/Perturb.Tests/EscapeTests.cs` and `typescript/test/escapes.test.ts`, each with a search and a join case; the Python and .NET harness suites gain an agent whose framework wraps the signal. Against the old engines 7 Python, 5 C# and 5 TypeScript tests fail. Sixteen mutation controls (six per Python and C#, four TypeScript) were each run by hand and caught; the C# oracle count is 604.

Next test: [#49](https://github.com/yoichiozaki/perturb/issues/49). An attached agent whose request handler raises its own exception after a fault (`raise AgentCrashed() from error`) is a finding: the harness requires the mark `answered`, so `explore` reports a violation of "The request gets an answer", while `answers=False` restores today's pass; a failing control names the broken rule or the exception.

### A crash is a finding (#49)

Problem: the attach harness noted a request handler's own exception as `agent_error` and judged only the environment. An agent that turned a fault into its own exception passed, and so did an Agent Framework or Microsoft.Extensions.AI agent whose framework gave up on a failed model call; a search whose control failed printed one line, with nothing a team could debug from.

Decision:
- `answers=True` (`HarnessOptions.Answers`), the default, adds `require` of the mark `answered` to every definition the harness writes, and the harness marks `answered` (as the agent) when `send` returns. A check rather than a host evaluator, so the CLI and the readers recompute it from the record; `answers=False` restores the old judgment exactly.
- A failed `require` of that mark reads "The request gets an answer", expected "an answer", actual "the request handler raised" and the exception's type, or "no answer". The handler's exception becomes the row's in-memory error through a session cause (`Session._cause`, `Trial.Cause`), set only when the scenario returned; an earlier error wins.
- The harness's own mark is not among a finding's steps.
- A search whose control fails appends the first failing control's row: its broken rules, its last eight steps, its issues when the outcome is not Failed, its exception as `Type: message`, and "Run the prompt without faults to debug it." The message is in that text only; the test writes the search and finds it in no file.
- An exploration keeps the definition's rows in memory as `baseline` (`Baseline`), in TypeScript too for parity, though TypeScript has no harness yet.

Evidence: the Python and C# harness suites test a crash through a brittle, a grouped and a crashing agent (3 cases each), the option turned off, and a failing control for a broken goal and for an exception (`ConnectionError` / `HttpRequestException` "cannot reach the CRM at startup"); the lost-reply finding's last step is `notify called`. With the old harness, three Python tests fail. The C# tests need the new option to compile, so the C# side rests on its seven mutation controls. A TypeScript explore test checks that a failing control's row stays in `baseline`. The Agent Framework (Python, chat and responses) and Microsoft.Extensions.AI (C#) harness tests now find the model faults that end the request in the framework's exception as a group of their own; they select groups by title. Reference application A is unchanged in both languages (7 tests each), since its host catches provider errors. Fourteen mutation controls (six Python, seven C#, one TypeScript) were each run by hand and caught; two C# controls were rewritten after the first versions did not compile (an unused variable is an error). The API snapshot only adds members. The C# oracle count is 609.

Next test: [#50](https://github.com/yoichiozaki/perturb/issues/50). `perturb explore experiments/stock/hold.json --variant fixed` passes: the ten `defer` placements where no other call waited are `ineffective`, not `incomplete`, while an `unknown` exposure stays `incomplete` and `inflight-missing` stays `incomplete` (`missing-4`).

### Placements that changed nothing (#50)

Problem: a candidate whose faults no treatment exercised was `incomplete`, and so was its search. `perturb explore experiments/stock/hold.json --variant fixed` left 10 of 55 candidates `incomplete` and exited 3: every `defer` on a call that no other call waited for changed nothing in any trial. A fixed agent could not pass, and `compare-search` named the wrong reason ("could not finish").

Decision ([ADR 0040](adr/0040-ineffective-placements.md)):
- A candidate is `ineffective` (v3alpha1 only) when all `trials` controls passed and every treatment is idle: Not Exercised with only `unexposed-N` issues, and every inject of those rules `ineffective`. An `unknown` exposure, a missing control or any other issue stays `incomplete`.
- An `ineffective` candidate is not extended, is not a finding and does not make the search incomplete. A search passes only if at least one candidate passed; a search whose every candidate changed nothing is `incomplete`.
- `boundary.ineffective` counts them. The readers recompute the verdict from the rows: the aggregate rule (issues all `unexposed-`, treatments `(0, 0, trials)`, every exposure `unknown == 0`) equals the per-trial rule because a candidate injects each rule at most once per treatment. Version 1 forbids the verdict and the field.
- `compare-search` gives "every later candidate changed nothing" when that is why the later search did not pass. The CLIs print "N placement(s) changed nothing", and the HTML report labels them "Changed nothing" and keeps them out of the links to failing combinations.

Evidence: [`conformance/boundary.json`](../conformance/boundary.json) gains the `hold` search (accepted: passed, 45 passed, 10 ineffective) and four forgeries (an ineffective candidate called incomplete, a missed one called ineffective, an `unknown` exposure, no evidence); every accepted case states `ineffective`. Each runtime has a native test that a placement that changed nothing is ineffective while an unreported effect stays missed, with an applied exposure and an `unreported` issue as negative controls. `compare.py` compares six searches with themselves through the three CLIs: `hold`, `inflight`, `inflight-late`, `inflight-retry`, `reconcile` and `refund-gate` exit 0, and `inflight-missing` exits 3. Observed counts with the fixed agent (passed, violation, incomplete, ineffective): hold 45/0/0/10, inflight 14/6/0/4, inflight-retry 31/2/0/6, inflight-missing 14/6/7/4, reconcile 19/4/0/0, refund-gate 17/0/0/0. Twenty-one mutation controls (seven per runtime) were each run by hand and caught. The C# oracle count is 615. The API snapshot adds `Boundary.ineffective` and the `CandidateVerdict` type. The report for `hold` was checked in a browser.

The push of `5fc112e` failed the Website build: Hugo with `--panicOnWarning` refuses raw HTML, and the #49 text wrote `<type>` outside a code span in ADR 0037 and this document. Both now say "and the exception's type".

Next test: [#53](https://github.com/yoichiozaki/perturb/issues/53). `compare-search` of `inflight` broken to fixed classifies 4 later findings as `masked` (supersets of a baseline finding) and 2 as `new`; depth 1 against depth 2 is `incomplete`, not `violation`; a change that makes a covered write vary between trials exits 3 and names the write.

### What the earlier search could not see (#53)

Problem: `compare-search` called every later finding whose exact fault set had not violated before `new`. A search does not run a superset of a finding, so a fix that removes one fault lets the later search run those supersets for the first time: `inflight` broken to fixed reported 6 new findings, 4 of them supersets of baseline findings. A later search deeper than its baseline, or with a kind the baseline did not register, reported every set the baseline could not reach as new. A known set that broke another check passed as persisting. And a change that made a covered call happen in only some trials took it out of the later search without a reason.

Decision (amendment to [ADR 0039](adr/0039-search-comparison.md)):
- The checks a finding broke are its `check-N` and `unhandled` issues. A later finding is `persisting` when its set violated before and it breaks no check the earlier finding did not break; otherwise it is `new`.
- A later finding whose set the earlier search did not run is `masked` when the set contains earlier findings, and `by` lists all of them. It does not fail the gate. It becomes a reason when it breaks a check that none of its `by` findings broke.
- A later finding whose set the earlier search did not run, or left incomplete, is `unsearched` when the earlier search could not have covered it: the set has more faults than the earlier depth or a kind only the later search registered, the earlier search was cut, or an earlier incomplete candidate is part of the set. It exits 3 with "explore the baseline again with the same depth, budget and kinds".
- A call in the earlier boundary is `lost` when the later search's `varied` names it after the same prefix set (the empty set for none). A call the agent no longer makes at all is not lost; its findings stay unresolved.
- Each side states its `depth` and `budget`. The verdict rule does not change: `violation` for a new finding or a failed later control, `incomplete` for any reason, otherwise `passed`.

Evidence: the new target `canary` (`issue_refund` and `refund_v2` writes, a `notify` call). Its broken agent notifies once; its fixed agent retries `notify` once and, in even trials, writes through `refund_v2`. [`experiments/compare`](../experiments/compare) holds `canary.json` (1 trial) and `canary-rollout.json` (2 trials). The three command lines write byte-identical `explore.json` for both variants of both, and the same lines, `changes.json`, `changes.xml` and exit codes for each comparison:

| Comparison | New | Persisting | Masked | Unsearched | Fixed | Unresolved | Lost | Exit |
|---|---|---|---|---|---|---|---|---|
| `canary` broken to fixed | 0 | 0 | 4 | 0 | 2 | 0 | 0 | 0 |
| `canary-rollout` broken to fixed | 0 | 0 | 4 | 0 | 2 | 0 | 1 | 3 |
| `inflight` broken to fixed | 2 | 0 | 4 | 0 | 3 | 0 | 0 | 1 |
| `inflight` fixed, depth 1 to 2 | 0 | 2 | 0 | 4 | 0 | 0 | 0 | 3 |
| `inflight-v1` as v3alpha1, fixed to broken | 0 | 4 | 0 | 0 | 0 | 2 | 0 | 0 |

In the `inflight` fix the four masked findings break another check than their baseline findings, which is the reason. Native tests: 14 Python, 13 C# and 13 TypeScript, covering the union of `by`, a masked finding of another check, the new obligation, each could-not-reach rule with a covered negative control, a lost call before and after a prefix with a not-varied control, and a removed call that is not lost. With the old classifier, seven Python tests fail. `conformance/compare.py` adds six comparisons: an early-cut baseline (3), masked (0), hidden (1), deeper (3), lost (3) and a removed call (0, unresolved only). Thirty-three mutation controls (eleven per runtime, three of them replacing controls whose target the rewrite moved) were each run by hand and caught. The C# oracle count is 621. The API snapshot adds `LostCall`, `SearchChange.By`, the three new `SearchComparison` lists and the sides' `Depth` and `Budget`.

Next test: [#51](https://github.com/yoichiozaki/perturb/issues/51). A tool that posts a refund and then raises leaves a `commit` in a `v3alpha1` record: `conformance/attempts.json` gains `commit-then-error` and `error-without-commit`, a search places `response_loss` on that call, and the same definition in `v1` keeps today's bytes.

### A write that raised keeps its effect (#51)

Problem: the engine read a write's receipt only when its action returned, and every adapter read its commit probe only after the inner call returned. A tool that posted a refund and then raised, as a gateway that answers 502 does, left the single event `call issue_refund`: a `committed` check could not name the attempt that posted, and no search placed `response_loss` on that call, because its site never committed.

Decision (amendment to [ADR 0021](adr/0021-attempt-evidence.md)): a host returns `Receipt.failed(error, committed)` (`Receipt<T>.Failed` in C#), with `committed` true, false or unknown. In `v3alpha1` the call records the commit, nothing or an `unknown` event and then raises `error`; a selected `response_loss` applies after the commit and raises in its place. In `v1` the call raises at once and records nothing, so `v1` records keep their bytes. The tool wrappers (Python `instrument`, C# `PerturbTools`), the Python Agent Framework middleware and the MCP and A2A wire adapters of the three runtimes catch any exception of the inner call but cancellation and Perturb's stop, read the probe once more, and report unknown when that read raises too. The C# harness's `Wiring.Tool` is unchanged: the harness runs `v1`, where a failed write only raises, so no test could see the change; [#72](https://github.com/yoichiozaki/perturb/issues/72), which gives the harness `v3alpha1` searches, must give it the same receipt.

Evidence:
- [`conformance/attempts.json`](../conformance/attempts.json) gains three records (twelve), whose workload counts the gateway errors reaching the writers in a metric `errors`. In `commit-then-error` the control commits at call 1 with `errors` 1 and the treatment's `response_loss` replaces the error (`errors` 0); `v1` loses nothing (Not Exercised). In `error-without-commit` the second writer commits, and `v1` passes. In `unknown-then-error` the control is Inconclusive (`missing-1`), and `v1` loses nothing.
- [`mcp-wire.json`](../conformance/mcp-wire.json) and [`a2a-wire.json`](../conformance/a2a-wire.json) gain `drop` and five cases each (53 and 64): the connection drops after the server took a write (commit, and a fault elsewhere is Not Exercised), the same with `response_loss` (Passed), before the server read it (no commit), after it while the ledger is down too (unknown), and after it in `v1` (it only raises). With the old Python adapters, three cases of each fail.
- Python tests a raising tool through `instrument` and through the Agent Framework middleware, and C# through `PerturbTools`, each after posting, before posting and with the ledger down, in `v3alpha1` and `v1`; with the old adapters the cases after posting and with the ledger down fail. A Python search of `commit-then-error` places `response_loss` on `post` #1 in `v3alpha1` and none in `v1`; with the engine raising first, it places none.
- Twenty-four mutation controls (ten Python, eight C#, six TypeScript) were each run by hand and caught. In the first run the final raise survived in all three engines, because the attempts workload caught the gateway error and the injected fault alike; the `errors` metric now shows it. Python's `check` also runs `test_tools.py`, and `check_http_dotnet` runs the C# tool test in its scratch copy. The C# oracle count stays 621.

CI: push run [52523242117](https://github.com/yoichiozaki/perturb/actions/runs/52523242117) of `ead92db` passed `compare` on every system, but `mutations-dotnet` failed on every shard before its first mutation: the scratch copy lacked `experiments/compare/canary.json` and `canary-rollout.json`, which #53's `SearchComparisonTests` read. The copy now includes them.

Next test: [#52](https://github.com/yoichiozaki/perturb/issues/52). A scenario that swallows the `ValueError` of `read` (or `write`, `call`, `mark`, `note`, or an operation after its session ended) with an invalid agent label ends the arm as Infrastructure Error in the three engines; a valid label still runs.

### Refused labels and late work latch (#52)

Problem: an operation, mark or note whose agent or name is not a label raised an error that nothing latched. A framework's agent name often holds a space (`Refund Agent`), and a tool-calling framework turns the error into a tool error, so the call never ran, the record did not show it, and both arms passed in `v1` and `v3alpha1` and in all three runtimes. Work on an arm that had ended, such as a note from a managed task that the runtime cancelled when an unhandled fault ended the scenario, failed the same way.

Decision ([ADR 0041](adr/0041-refused-labels-and-late-work-latch.md)): both are host defects that latch. Python's `_dispatch`, C#'s `DispatchAsync` and TypeScript's `dispatch` check the agent first through a latching helper (`_label`, `Labelled`, `labelled`), mark and note check their name and agent through it, and the ended branch of Python's `_guard`, TypeScript's `guard` and C#'s `EnsureActive`, with the `completed` check in `DispatchAsync`, latches its error. C# keeps that early check because its cancellation check would otherwise throw first; in Python and TypeScript the guard at admission already latches, and an early check there survived its mutation control, so it was removed. Adapters that check an agent when they are built still raise at once.

Evidence:
- [`conformance/latched.json`](../conformance/latched.json) holds fourteen cases that `test_latched.py`, `LatchedTests` and `latched.test.ts` run: a read, write, call, mark and note with an invalid agent (and a mark and note with an invalid name), each entry point again from a managed task after the arm ended, and a valid agent and a valid mark that must still run. With the old engines, twelve cases fail in each runtime and the two valid ones pass.
- Thirteen mutation controls (four Python, five C#, four TypeScript) were each run by hand and caught. The C# oracle filter adds `LatchedTests`, its scratch copy adds the vector file, and the count is 635.

Next test: [#54](https://github.com/yoichiozaki/perturb/issues/54). With `trials: 2` and an agent whose SDK error escapes under the definition's fault, `explore` runs the definition's controls only, so the search still gets its candidates; a `boundary.json` forgery whose baseline holds a treatment is refused, and a failing control still stops the search.

### Exploration baseline runs controls only (#54)

Problem: `explore` ran the whole definition to find the calls to search, and a run stops at a treatment that ends it. [`grounded-archived.json`](../experiments/explore/grounded-archived.json) has two trials and a `replace` fault whose value the fixture does not hold, so its treatment raises a host error. `perturb explore experiments/explore/grounded-archived.json --variant fixed --depth 1` printed "control incomplete: the control must pass to explore", exit 3, with the baseline (1, control, Passed), (1, treatment, Infrastructure Error); trial 2's control never ran and nothing was searched, in all three runtimes.

Decision ([ADR 0042](adr/0042-baseline-runs-controls-only.md), amending ADR 0025): the internal run takes a controls-only flag (Python `_run(..., controls=True)`, C# `RunCoreAsync(..., controls: true)`, TypeScript `runArms(..., controls)`), and `explore` uses it for the definition. The readers read `boundary.baseline` as a record of control arms only (`_read_document(..., controls=True)`, `Run.FromRecord(..., controls: true)`, TypeScript's internal `readRun`), so a baseline holding a treatment is refused. Candidates, evidence and `extended` are unchanged, and `v1` explorations keep their bytes.

Evidence:
- The same command now explores 3 of 3 eligible fault sets (2 passed, 0 violation, 1 incomplete), `complete` true, exit 3, with the baseline (1, control, Passed), (2, control, Passed). The three CLIs write it byte for byte and each verifies another's file with the same lines.
- [`conformance/boundary.json`](../conformance/boundary.json) adds the `archived` search with the accepted case `treatment-ended-the-definition` (eligible 3, attempted 3, passed 2, incomplete 1, exposed 3, incompatible 2) and the forgery `baseline-holds-a-treatment`; `baseline-truncated` and `baseline-gather-erased` now edit the controls-only baseline. The three CLIs refuse the forgery with exit 2 and accept the new case with exit 3.
- Each runtime's explore test (`test_the_baseline_runs_only_the_definitions_controls`, `TheBaselineRunsOnlyTheDefinitionsControls`, "the baseline runs only the definition's controls") replaces the old test that expected such a search to stop: an agent whose definition's treatment aborts now gets its two candidates, and as a negative control a failing control still stops the search with no candidate. With the old engines and readers, three tests fail in each runtime: the new boundary case, the forgery and the explore test.
- Twelve mutation controls (four per runtime: the explore call, the engine's arm loop, the reader's controls mode and the reader's call) were each run by hand and caught. The C# scratch copy adds `grounded-archived.json`, and the oracle count is 637.

Next test: [#48](https://github.com/yoichiozaki/perturb/issues/48). With rules `[delay(ms=200), fail]` on one call and a host that bounds that call to 20 ms and catches the timeout, every record the three engines write must round-trip through their readers (today Python writes `Not Exercised [miss-2]`, which its reader refuses); and in TypeScript a child that calls `stop()` when its treatment's unhandled fault cancels it ends the arm `Aborted`, as in Python and C#.

### Cancelled requests and joined children (#48)

Problem: a request cancelled on its own, while its arm went on, could drop the fault its arm claimed to inject. With rules `[delay(ms=200), fail]` on one call and a host that bounds the call to 50 ms and catches the timeout, Python and C# recorded `Not Exercised [miss-2]` for the treatment, which their own readers refuse, and TypeScript ignored the request's `AbortSignal`, so the call waited out the delay. A custom handler cancelled before it answered left its injection `unknown`; a deferral cancelled while it held a `fail` stayed `ineffective` although another call had gone first; TypeScript's adapters answered an aborted request with an injection and noted a body read that the request's own abort ended as a provider error; TypeScript did not join the children an escaping fault left running, so a child's cleanup overlapped the next arm and a child that stopped in its cleanup did not abort its arm; and a TypeScript caller's abort that arrived while the last arm stopped or was judged was lost.

Decision ([ADR 0043](adr/0043-cancelled-requests-and-joined-children.md), amending ADR 0041): a call owes an injection while a selected rule is not yet recorded, while a custom handler has not answered, or while a deferral holds a terminal `fail`, `timeout` or `replace`; a delay owes what comes after it. A request cancelled while its call owes an injection latches a defect and every later entry point of the session raises it, so the arm ends as Infrastructure Error and its record stays readable. A cancelled deferral records its exposure as a resumed one would. TypeScript adds `PortOptions.signal` and `PortReadOptions.signal`, which the wrappers fill from the wrapped request, aborts and joins unfinished children and members in `finish`, and checks the caller's signal before it returns a run.

Evidence:
- [`conformance/cancellation.json`](../conformance/cancellation.json) holds six arms that `test_cancellation.py`, `CancellationTests` and `cancellation.test.ts` drive natively: a cancelled delay before a `fail` in `v3alpha1` and `v1`, a cancelled custom handler and a cancelled deferral that holds a `fail` end as Infrastructure Error with the same events in the three runtimes; a cancelled delay that is its call's last rule and the same delay uncancelled pass. Every reader refuses the five forgeries. With the HEAD engines, the four owing cases fail in Python and C#; in TypeScript three fail and the custom handler hangs, and the two negative controls pass everywhere.
- Child tests in the three runtimes: a child that the arm cancels cleans up (rows Passed, Failed, Passed, Failed; the next arm sees the cleanup) and a child that stops in its cleanup aborts the arm. Caller tests in the three runtimes: a caller's cancellation that arrives while the arm stops, or while a judgment runs on an arm that a latched defect ends, rejects the run. With the HEAD TypeScript sources, the child, caller and wrapper tests fail; Python and C# already passed them.
- TypeScript adapter tests: an aborted request on a `fetch` `fail`, an MCP `replace` and an A2A `task_failed` placement is neither sent nor recorded; a request aborted in a 10 s delay rejects within 5 s with its reason and records the delay; an injected timeout stays distinct from a cancellation; a body read that the request's own abort ends notes no `errorNote`.
- Twenty-one mutation controls (four Python, four C#, thirteen TypeScript) were each run by hand and caught; the TypeScript `sleep` control is caught by the `fetch` suite, which the runner runs for every `engine.ts` mutant. A first version of the TypeScript run checked the caller's signal inside the judgment as well, which no test could tell from the check before the return; it was removed. The C# scratch copy adds `cancellation.json`, the oracle filter adds `CancellationTests`, and the oracle count is 647.
- Python 1,177, C# 1,195 and TypeScript 1,532 tests pass locally.

Next test: [#56](https://github.com/yoichiozaki/perturb/issues/56). Two definitions that differ only in the order of the keys of `domains` must be accepted by `compare`, `pool` and `compare-search` in the three runtimes, from one reversed definition in `conformance/outage.json`; changed members or reordered faults are still refused.
### Domains in canonical order (#56)

Problem: the contract says an object's member order carries no meaning, but two definitions that differed only in the order of their `domains` (`{"payments": [...], "messaging": ["notify"]}` against `{"messaging": ["notify"], "payments": [...]}`) were two designs. Python compared the parsed domains as an ordered tuple and TypeScript compared definition text, so `compare` and `pool` refused the pair in both and `compare-search` refused it in TypeScript; C# compared with `JsonElement.DeepEquals` and accepted. Each runtime also wrote the domains in the order given, so one design had two records.

Decision (amending ADR 0030): the parsers sort the domains by the ordinal order of their names (Python `_domains`, C# `ReadDomains`, TypeScript `domains`), so the canonical definition, the record and every design comparison see one order. Each domain's operations, the faults and the checks keep their order. The three runtimes re-parse a definition before running or exploring it, so every design they compare is canonical; the equality code itself did not change.

Evidence:
- [`conformance/outage.json`](../conformance/outage.json): the `two-domains` canonical form now lists `messaging` first, a new definition gives them in that order, and each suite checks the key order. Three `designs` pairs run natively in `test_outage.py`, `OutageTests.DesignVectors` and `outage.test.ts`: the reversed domains write one record and pass `compare`, `pool` and `compare-search`; another member list (`notify` added to `payments`) and the faults in another order are refused by all three. With the HEAD parsers, `two-domains` and `domains-reversed` fail in each runtime and the two refusals pass.
- `verify_domain_order` in `conformance/compare.py` runs the pairs through the three command lines (19 s locally): each writes one record for both orders, and `compare`, `pool` and `compare-search` across command lines give a verdict for the reversed pair and exit 2 for the others. With the HEAD Python parser it fails on the record bytes against TypeScript. A record whose design lists its domains unsorted still replays in the three CLIs (exit 0), so records written before the change verify.
- Three mutation controls, one per runtime (the sort), were run by hand and caught. The C# oracle count is 651 (956 trx rows).

Next test: [#55](https://github.com/yoichiozaki/perturb/issues/55). A model response that repeats a property, a lone surrogate the rewrite does not read, an index written `1.0`, an array index and an output item whose `type` is an array, under `truncate`, `content_filter` and `malformed_arguments`, end the arm as Infrastructure Error in .NET as in Python and TypeScript, and .NET decodes zlib `deflate` bodies.
### Model bodies read alike in .NET (#55)

Problem: the .NET `FaultHttpHandler` read a model body for a rewrite with `JsonNode`, while `FaultTransport` and `faultFetch` read it as Python's `json.loads` does. A repeated property threw an `ArgumentException` that no filter named, so the client saw it and, in `v1`, an agent that swallowed it passed although the fault never acted. A lone surrogate outside the text threw in `Canonical`. `1.0` and `1` were two indexes and an array index was accepted. An output item whose `type` is an array was kept. A zlib `deflate` body ended the arm.

Decision (amending ADR 0013): `ModelResponses` reads JSON with its own `Utf8JsonReader` tree builder. A repeated property keeps its last value in its first place, strings are unescaped by hand so a lone surrogate survives, and numbers keep their text. It writes JSON as `json.dumps` does, escaping everything outside printable ASCII. Indexes are keyed as Python's dict keys them, with `1`, `1.0` and `true` as one key. An object or array where Python hashes a value throws, an output item's `type` included, in the JSON and the streamed path.

Decoding moves into the read of the real body, as in httpx and fetch:
- zlib `deflate` is read before raw deflate, and a coding the handler does not know stays as it is.
- A body that does not decode reaches the client as an `HttpRequestException` (`InvalidResponse`), with the error note, and leaves the effect `unknown`.
- `RewriteAsync` turns every other exception of the rewrite into a defect.

Python's reference behavior was measured first:
- A streamed inner transport serving corrupt gzip gives `DecodingError` in both arms, the `model_error` note and exposure `unknown`, so `v3alpha1` is Not Exercised and `v1` passes.
- `x-unknown` and `gzip, x-unknown` are rewritten, and the rewrite is applied.
- Node's fetch rejects corrupt gzip with `TypeError: terminated` (`Z_DATA_ERROR`). It leaves an unknown coding as it is, but decodes nothing in `gzip, x-unknown`; ADR 0013 records that limit, as the adapter cannot tell.

Evidence:
- `truncate.json` and `content-filter.json` add ten cases each and `malformed-arguments.json` seven, for JSON and streams; a null `rewritten` ends as Infrastructure Error although the scenario swallows the exception. Among them is `item-type-array-added`, an array type in `response.output_item.added` only, which isolates the streamed hash.
- The three harnesses compare a raw-text body after parsing it alike.
- Results: Python 130, TypeScript `fetch` 242 and .NET adapters 265 pass.
- With HEAD's `FaultHttpHandler.cs` and `ModelResponses.cs`, 32 .NET rewrite tests fail: 26 vector cases, zlib, the two unknown codings and the three bodies that do not decode. The cases that cut the JSON short, add a value after it or break its UTF-8 pass on both and guard the new reader.
- Fourteen mutation controls were run by hand and caught, eleven C# and three TypeScript. The filter of every exception in `RewriteAsync` has no control: `Rewrite` wraps whatever reading throws, and `Canonical` reads what `Rewrite` read.
- Wave3: the #48 commit left `Wave3ProbesDirectStopCancellationSyncSendSseUtf8GzipAndDeepJson` expecting Not Exercised. The quick gate does not run that suite, so `adapter-tests` failed in run [52545342985](https://github.com/yoichiozaki/perturb/actions/runs/52545342985); the test now expects Infrastructure Error.
- Stale controls: the same run failed the Python and TypeScript mutation gates on three controls whose text #48 and #56 had changed (`engine.py`'s deferral exposure, `model.ts`'s domain order, `a2a.ts`'s offers). Each now matches its code and was caught by hand. A scan of the 1,039 controls that name a file found no other stale text.

Next test: [#57](https://github.com/yoichiozaki/perturb/issues/57). `run` and `explore` into a folder that holds another command's results exit 2 before any arm runs. A semantic command refuses an ordinary folder and the reverse, and a sentinel file survives. Two harness searches into one folder leave no stale `stage-2`. A pytest test calling `perturb_report` twice keeps both reports.
### Output folders claimed before any work (#57)

Problem, reproduced in the three runtimes before the change:
- `perturb explore` into a folder that held `run.json` or `pool.json`, and `perturb run` into one that held `explore.json`, ran every arm and then refused the folder, so the work was lost.
- `semantic run` and `semantic explore` replaced an ordinary `run.json` or `explore.json` and removed only `finding-1.json` and `finding-2.json`, leaving `explore.html` and `finding-3.json` of another command beside the semantic record. An ordinary report or exploration replaced a semantic record.
- A one-stage harness search written where a two-stage one had been left `stage-2` behind, and `Search.summary` counted a call that only some trials made once per stage and candidate.
- The pytest plugin's second `perturb_report` in one test replaced the first.

Decision ([ADR 0045](adr/0045-output-folders.md); 0044 is reserved for the coding agent's #64): one claim table in each runtime (Python `perturb.reporting.claim`, C# `Reports.Claim`, TypeScript `claim`), called by every writer and, after argument checks and before any input is read, by every command line. Ordinary and semantic outputs refuse each other's folders; a file is semantic only if it parses within the semantic size limits as a `perturb.dev/v2` object. The semantic commands remove every stale `finding-N.json`. `Search.write` claims every stage first and removes stage folders that hold only its own files; the summary dedupes a varied call by operation, agent and invocation. The pytest plugin numbers its folders.

Evidence:
- [`conformance/claims.json`](../conformance/claims.json): 32 cases (empty folders, each output against each kind of file, folders named `run.json`, a byte order mark, a file of exactly 4 MiB and one byte more, a repeated `apiVersion`, an array, a NaN, bytes that are not UTF-8) that `test_claims.py`, `ClaimTests` and `claims.test.ts` run against `claim`. Each suite also runs nine command lines into a refused folder with a missing input: exit 2, the folder's message and a byte-for-byte unchanged folder, so the claim precedes the read. A dry run claims nothing; ordinary and semantic commands refuse each other's folders and leave a sentinel; the semantic writer removes `finding-1`, `-3` and `-12` but keeps `finding-x`.
- Harness tests in Python and C#: a stale `stage-2` is removed while a `stage-3` holding a foreign file stays; a refused `stage-2` leaves `stage-1` unwritten; a call made in two trials counts once.
- `verify_output_claims` in `conformance/compare.py` runs six refused folders through the three command lines and compares their exit codes and messages.
- Forty-six new mutation controls (17 Python, 17 C#, 12 TypeScript) were each run by hand and caught, and five older controls whose text moved into the claim table were repointed and caught again. The C# scratch copy adds `claims.json` and `experiments/semantic/refund.json`, the oracle filter adds `ClaimTests`, and the oracle count is 699. A scan of the 1,085 controls that name a file found no stale text.
- Locally: Python `test_claims` and `test_harness` 78 passed; C# `ClaimTests`, `HarnessTests`, `CliTests` and `ExploreTests` 126 passed; TypeScript `claims`, `cli` and `compare-search` passed.

Coordination: #60, #64, #70 and #92 are assigned to the Copilot coding agent; its pull requests from `copilot/` branches merge themselves (squash) once they leave draft and the required checks `qualified` and `build` pass, under the ruleset "main: qualified before merge". When one merges, copy its CHANGELOG and Status text here; since #67 the C# mutation shards count the oracle tests from a run of the unchanged tree, so there is no count to update.

Next test: [#58](https://github.com/yoichiozaki/perturb/issues/58).

### One command line in three runtimes (#58)

Problem, reproduced before the change:
- C# read `--seed +5` as 5, refused `--seed=5`, `run --dry-run PATH` and options after the path, and read `run --help` as a file. TypeScript read `--out -5` and `--out "-x y"` as options, stopped `--help` at an unknown option before it, and checked integers only after reading every option. A `--stop-file` of spaces named a file (or, on Windows, the current folder); `explore` had no `--stop-file`; no command line had `--version`.
- `validate <folder>` listed files in the file system's order in .NET and by UTF-16 unit in TypeScript, and read a folder named `x.json`.
- .NET wrote `stats.json`, `pool.json` and `comparison.json` compact, with `1` for `1.0`; `run.json` with the design's fields in `_ordered` order and the record's `manifest` before `verdict`; `junit.xml` with a double-quoted declaration and LF line ends; `\u003C` and its kin in upper case; and printed its summaries compact. `compare.py` compared files only between Python and TypeScript.
- On Windows, Python could not print `😀` to a pipe (cp932: `UnicodeEncodeError`, exit 2) and .NET printed `??`; this surfaced when `compare.py` first ran `validate` on non-ASCII names through the three command lines.

Decision ([ADR 0046](adr/0046-one-command-line.md)): one grammar, argparse's in Python 3.11 to 3.13, in the three command lines. C# has a new reader, `Perturb.Cli.Arguments` (`Options`, `UsageException`, `HelpException`, `CodePoints`), and the dispatch in `Program.cs` uses it; TypeScript's `parse` follows argparse's value rule, help rule, deferred unknown options and immediate integer check. `--version`, `explore --stop-file` and a blank stop file are refused alike, and `validate` reads regular files in code point order. .NET writes the Python SDK's bytes: an internal `PythonJson` (compact, spaced and indented layouts, `ensure_ascii` escaping, Python float `repr`, number literals read as Python reads them), a `double` converter on the statistics' options, `Run.ToJson()` in the record and definition order of Python's `document()`, ElementTree's `junit.xml`, the platform's line ends, and the report's embed built from those documents. Python and .NET write UTF-8 to a pipe or file, and a terminal keeps its encoding.

Evidence:
- [`conformance/arguments.json`](../conformance/arguments.json): 41 cases (the issue's table, help before and after errors, `--`, repeated options, negative numbers and spaces as values, blank stop files, integers with `+`, a space or another script's digits, `--version`) and a folder whose names sort differently by code point, UTF-16 unit and case. `test_arguments.py`, `ArgumentTests` and `arguments.test.ts` run them; on the old command lines 7 Python, 12 TypeScript and 32 C# tests failed. Python and C# also test that a pipe gets UTF-8 under `PYTHONIOENCODING=latin-1` or `LC_ALL=en_US.ISO-8859-1`; without the change Python exits 2 and .NET prints `??.json`.
- C#: 17 float cases through `Statistics.ToJson()` (`1e-05`, `-0.0`, `1e+16`, `9999999999999998.0`, a 17-digit failure rate), a record with non-ASCII, control characters, `-0`, `0.5e1`, `2.50` and a 21-digit integer, and the files and printed line of a broken refund run. Three `CliTests` and `StatisticsTests` assertions that pinned the old compact bytes now pin Python's. All 1,307 C# tests pass.
- `compare.py`: `same_files` takes every command line's folder, so every run, comparison and pool that it compared between Python and TypeScript is now compared with .NET too, and the pool and bound checks compare printed lines across the three. `verify_cli_text` runs the 41 vectors through the three command lines (same exit codes, same dry-run plans), the `validate` order and a stopped `explore`. Locally, `verify_cli_text`, `verify_pools`, `verify_bounds` and `verify_tolerance` passed; a scratch run of the 26 non-semantic definitions in both variants, `compare` and mixed pools gave byte-identical files and lines from the three command lines, floats included.
- Forty-six new mutation controls (6 Python, 29 C#, 11 TypeScript) were each run by hand and caught; one C# control first aimed at the semantic command's stop check survived, and was moved to `explore`'s. The C# scratch copy adds `arguments.json` and `experiments/explore/refund.json`, the oracle filter adds `ArgumentTests`, and the oracle count is 762 (1,067 trx rows, checked against a run of the filter). TypeScript runs the `arguments` suite first for `cli.ts`.

Open: each command line prints its own SDK's version (Python and .NET `1.0.0`, TypeScript `0.1.0`; since #67 one release, TypeScript's with `-preview`); help text is argparse's in Python and one usage text in .NET and TypeScript, so `compare.py` compares only help's exit code. Error messages outside the grammar (for example a refused manifest value) still differ in a final period between .NET and the others.

Next test: [#59](https://github.com/yoichiozaki/perturb/issues/59).

### Reproduce what the harness states (#59)

Problem, reproduced before the change:
- `reproduce` checked only that each goal a definition named exists. A finding saved with `max 2` where the harness states `max 1`, or without one of the harness's goals or rules, or with a rule the harness does not state, ran and passed what the harness itself fails. C#'s `ReproduceAsync(path)` read the file whole and accepted a byte order mark that `Experiment.load` refuses.
- Python stopped following identity for a value it could not weakly reference: `environment=lambda: SHARED` with a dict, a list or `None`, and an agent class with `__slots__`, ran with no check, so a later arm could start from an earlier arm's state. C# skipped value types the same way.
- A step named the last call before its event, so a deferred write inside `session.gather` whose reply was lost was blamed on a call made after it. A violation of a check outside the rule's own checks printed the rule's text.
- Rule ids lowered the whole text first: Python turned `İ` into `i` and a combining dot, .NET kept it, and the Kelvin sign became `k` in both, so one rule text had two ids.

Decision ([ADR 0047](adr/0047-reproduce-what-is-stated.md), amending [ADR 0037](adr/0037-attach-an-existing-agent.md)): a harness reproduces only the checks it states. `reproduce` compares the definition's checks with the harness's rule by rule (goal and rule texts, ids, kinds, events, bounds, the answer check) and refuses any difference before any request, naming the rule and both values; `historical=True` (`historical: true`) runs the saved checks on purpose. C# reads a finding file with the 64 KiB cap and refuses a byte order mark. An environment or agent factory that returns `None`/`null`, or a value whose identity cannot be followed (Python: no weak reference; C#: a value type), is refused before the first arm with a message that says what to return. A step names the call its event carries (v3 `call`), and falls back to the last call for v1. A rule id is the ASCII words of the text, each lowered alone.

Evidence:
- [`conformance/rule-ids.json`](../conformance/rule-ids.json): 15 texts and ids (İstanbul, `ID İD id`, Kelvin, long s, `ß`, fullwidth and Arabic-Indic digits, a long text with a leading digit) and two texts with no ASCII word that both SDKs refuse. Python and C# read the same file.
- Python `test_harness.py`: drift (weaker bound, omitted goal, unknown rule, no answer check, two answer checks) is refused with no request sent; a changed or added harness rule refuses the old finding, and a finding saved by the current harness still fails the naive agent and passes the fixed one; historical replay of `max 2` passes and of `max 0` fails with "expected at most 0, actual 1"; isolation of a dict, a shared dict, a list, `None` and a slotted agent is refused, and a fresh wrapper passes; a deferred write that loses its reply is named in its own step. 57 passed; 17 fail on the old harness.
- C# `HarnessTests`: the same drift, change, historical, file-reading (BOM, 64 KiB), identity (null, record struct environment and agent) and deferred-write cases. 56 passed; on the old harness they do not compile, because they name `historical`.
- Twenty new mutation controls (9 Python, 11 C#) were each run by hand and caught. The C# scratch copy adds `rule-ids.json`, and the oracle count is 782 (1,087 trx rows).
- Locally: `samples/diy`, the reference support finding tests, Perturb.Extensions.AI's harness tests and the integration harness tests (`-k harness`) pass.

Fixed with it: `conformance/compare.py` still expected `truncate` and `content-filter` to refuse only `object-index` and the two defects, while #55 (`fd438d7`) added refusals for an array index and array item types; push run 52563343894 of `057560e` failed `compare` there on Linux and macOS. The expectation now lists them.

Open: TypeScript has no attach harness yet ([#89](https://github.com/yoichiozaki/perturb/issues/89)); when it lands it must read `rule-ids.json` and refuse drift alike.

Next test: [#61](https://github.com/yoichiozaki/perturb/issues/61) (#60 is with the Copilot coding agent).

### Records no runtime writes (#61)

Problem, reproduced before the change: the three readers accepted ten forged `v3alpha1` records that no runtime writes, each written by the Python engine and then edited (`conformance/attempts.json`, `outage.json`, `profiles.json`).
- A deferral recorded `applied` with nothing after its call's last injection: the row ended, or only a mark recorded between the call's injections came before it. The engine holds a call's deferrals after its last injection, so neither witnessed it.
- Two deferrals of one call with different exposures, although they wait once, together.
- A `response_loss` recorded at a later time than its commit, and a treatment that claims a pass after a delay past 86,400,000 ms, which stops the arm at the delay.
- An `unknown` event of a profile's read: the profile row check looked only at `commit`.
- A definition with `replace` on the operation of a `committed` check. The parser refused only `replace` with `response_loss`.
- An exploration whose committed-checked write never commits relisted that write as a `call`: no event and no fault showed it was a write.
- `proposal.v1` facts bound by fixed anchors (1 in a control, 2 in a treatment), so a note before the model call failed a genuine exposure, while a proposal recorded before the model call, swap facts recorded before the swap and a dispatch recorded after the post were accepted.

Decision: the readers follow the engine. The attempt replay keeps the time of the commit that owes a loss, the exposure of each call's deferrals, and the calls whose applied deferral is still unwitnessed: a mark while the current call owes an injection keeps it unwitnessed, and so does the end of the row. A floor past the clock's limit needs an Aborted row. The profile row check covers `unknown`. A `committed` check makes its operation a write for the parser's conflict check, with one message in the three SDKs, and for the exploration reader. The proposal judge no longer counts anchors; the evaluator binds the wire facts and `proposed` to the delivery (the first `model` call, or its injection) and the first dispatch to before the `post` call that committed. A dead check that an exploration's reads and writes are disjoint was tried and removed: the parser and the search replay already refuse every such document.

Evidence:
- `attempts.json` gains 4 forged records; `outage.json` gains a `clock` section (definition, operations, 4 host scripts with their full results and 2 forgeries) that each suite runs with a native host; `profiles.json` gains the forgery `unknown-effect-on-a-read`, a `refusal` on each proposal edit, and 4 new edits, one of them (`note-before-the-model-call`) accepted with verdict `passed`. Native tests in each SDK: a committed-checked write that never commits is listed as a write, and relabelled as a call is refused; the parser refuses `replace` with a committed check.
- With the old readers, 13 of the new Python tests, 10 C# and 13 TypeScript fail; the clock runs themselves pass on both, since the engines do not change. The adapter proposal tests (151, `-k proposal`) still pass, so streamed and JSON proposals bind as before.
- Thirty-three mutation controls (11 in each SDK) were each run by hand and caught. The C# oracle count is 794 (1,099 trx rows); `semantic_proposal.ts` joined the TypeScript first waves, and `reader.ts` runs `profiles` first too.

Next test: [#62](https://github.com/yoichiozaki/perturb/issues/62).

### Search record bounds (#62)

Problem, reproduced before the change:
- A definition of 24 roles with 64-character names and 31 or 32 `permits` checks fits in 64 KiB, but its finding took 66,496 bytes or more indented, which `run` refuses.
- `explore.json` was indented and unbounded, so a wide search with many trials could write a document no reader opens.
- Python refused the `varied` calls of a search whose three trials each called as another agent: its bound was `(budget + 1) × max_calls`.
- Python's reader accepted five of the seven new forgeries in `boundary.json`: a candidate that passed without exposure, one that missed yet was exposed, an issue past the checks, issues out of order and an unshown issue with one trial. C# added counts before bounding them, so `int.MaxValue` treatments wrapped.
- C# derived designs through the 64 KiB input parser and threw `FormatException` in a search of a definition near the limit.

Decision ([ADR 0048](adr/0048-search-record-bounds.md)):
- A `v3alpha1` `explore.json` is compact, and the search tracks an upper bound of it (the skeleton with nine digits per count, plus each recorded part and its separator). It stops before a candidate would pass 96 MiB, counting the sets it left in `omitted.size`.
- A finding is indented when it fits in 64 KiB with the platform's line ends, else compact, else refused before any file is written. The readers bound each count before adding it, and bound issues by the checks and rules (two digits at most), in the first trial's order.
- With one trial the counts must be exactly the evidence's. `varied` is bounded by `(1 + extended) × trials × max_calls`.

Evidence:
- `boundary.json` gains seven forgeries; every accepted search states `"size": 0`, and all three CLIs refuse 51 forgeries (`verify_search_boundary`).
- Four tests in each runtime:
  - a lowered limit ends the search: whole + 122 completes; whole + 121 records 8 candidates and omits 1 by size, identically in the three runtimes;
  - the varied calls of three agents read back;
  - a finding over 64 KiB indented is written compact;
  - a finding of 65,591 bytes even compact is refused, with nothing written.
- A command-line test in TypeScript and C# lowers the limit and reads the size line.
- `verify_record_bounds` in `conformance/compare.py`: the three CLIs write one compact finding of 55,393 bytes (66,496 indented) and an identical compact `explore.json`, and each runs another's finding to its violation.
- Thirty-nine mutation controls (13 per SDK) were each run by hand and caught. The C# oracle count is 805.
- TypeScript's `pythonJson` moved to `model.ts`, because `exploration.ts` may not import `report.ts`; `report.ts` re-exports it.

CI repair in the same milestone (`1c8eadd`):
- Three mutation controls still named command-line code that #58 rewrote.
- The C# mutation scratch, like the Extensions.AI one, is now resolved. On macOS, restore named the referenced projects under `/private/var` and the test project under `/var`, and the command line that `ArgumentTests.APipeGetsUtf8WhateverTheConsoleEncoding` starts could not load `Perturb.dll`.

Next test: [#63](https://github.com/yoichiozaki/perturb/issues/63).

### The explore report states what the search did (#63)

Problem, reproduced with HEAD's template:
- On the broken search of `experiments/attempts/inflight.json`, `explain("check-4", ...)` read "undefined within undefined steps of undefined", because `describe` had no case for `committed` (nor for `attested`).
- `unexposed-1` was printed as its bare code.
- On `experiments/domains/reconcile.json`, the overview listed the outage as "every call of undefined", although `_effects` (and its C# and TypeScript counterparts) never place an outage.
- `outage` and `release` events were labelled "Call", and no event showed its `time`.
- `decided` gave any check the decision at the index of the fact checks before it, so a violated `max` check at index 0 got the first `count` check's decision. A profile's second `attested` check got the first one's.
- The `v3alpha1` built-in targets had no `perturb run` reproduce line.

Decision:
- The template that Python reads, .NET embeds and TypeScript copies now describes `attested` (profile name and check), `before` (with its reset), `within` and `committed` explicitly. Any unknown kind prints its own fields.
- `unexposed-N` and `miss-N` are explained with the rule's text. An outage rule reads "outage of D for N ms after X until Y".
- A new `searched()` splits the definition's rules into the ones a search places and the ones it does not. Outages go under "Not searched" with "no candidate takes a domain down" (until #76, which places them and removed that list).
- Events are labelled Outage and Release, and every timed event shows "at N ms".
- Decisions belong to `count`, `permits` and `attested` checks, in check order, and other checks get none.
- `runnable()` knows the 15 built-in targets.
- No record, schema or contract changes, so there is no ADR. The CSP digest of the main script is updated.

Evidence:
- `typescript/test/explore-page.test.ts` runs the page's functions with `vm.runInNewContext` on real searches. Four tests:
  - every check kind and a profile's attested decisions (`experiments/profiles/refund-stale.json`);
  - inflight's committed and unexposed issues;
  - reconcile's unplaced outage and timed events;
  - a `max` + `count` probe, whose `max` explanation carries no decision.
  All four fail on HEAD's template.
- Twelve mutation controls on `../../python/perturb/explore.html`, one per rule, run that suite. Each was run by hand and caught. The template is one file for the three runtimes, so its controls live in the suite that executes it.
- `test_report_scripts_permitted_and_init_in_sync` checks the CSP digest.

Next test: [#65](https://github.com/yoichiozaki/perturb/issues/65) ([#64](https://github.com/yoichiozaki/perturb/issues/64) is delegated).

### Reference application A: one change per request, and a handoff that exists (#65)

Problem, reproduced before the change:
- **Two changes for one request.** Under `enforced`, the idempotency key of a change was conversation, customer and plan. A model that retried a change for Plus, after the acknowledgement of the change to Unlimited was lost, made a second change. The naive application with the same model breaks "at most once" and the confirmation rule.
- **A promise without a ticket.** When the first model turn failed, the enforced host promised a follow-up and created neither a ticket nor an audit entry. No rule saw it: invariants read the CRM, whose audit was empty, and the goal judges only controls.

Decision:
- **Request id.** `handle` and `HandleAsync` bind a request id once, at entry: a `ContextVar` in Python, an `AsyncLocal` in C#.
- **Desk state.** Each agent's CRM and conversation live in a weak table keyed by the agent: `WeakKeyDictionary` in Python, `ConditionalWeakTable` in C#. The public signatures are unchanged.
- **One change per request.** The enforced key is conversation/request/customer. The CRM keeps each key's plan: the same plan returns the change, and another plan is refused with "This request already changed the plan to unlimited (change N)".
- **Answers are recorded.** Every desk records its answer in the CRM (`answered`, with the request).
- **Handoff before the promise.** The enforced desk calls `hand_off` before it promises. Tickets name their request, and a request gets one ticket.
- **New invariant.** "A promised follow-up has a ticket" (`followed_up(FOLLOW_UP)`, `FollowedUp(FollowUp)`).
- **Unchanged searches.** The searches of the three policies find what they found: naive and guarded reach the desk's promise only with two failed model turns, which the tool-combining stage does not try, and enforced now hands off.

Evidence:
- Three tests in each language, with the full reference suites passing (10 Python, 10 C#):
  - a CRM test: same plan, other plan, another request, escalation then handoff;
  - the lost acknowledgement with a Plus retry;
  - the failed model turns.
- The naive run's summary matches `reference/support/expected/follow-up.txt` in both.
- `check_reference_python` and `check_reference_dotnet`, run by the adapters gate's mutation part, hold seven controls each. Each one undoes a rule:
  - the plan back in the key;
  - no request bound;
  - no handoff;
  - no recorded answer;
  - no conflict;
  - no ticket dedupe;
  - an inverted promise match.

  Run by hand: 7 of 7 caught in each language. `_check_extensions` now takes a test project and a base folder, and copies the reference application into its scratch tree.
- `mypy --strict` and both C# format checks pass. The SDKs, records and contract do not change, so there is no ADR or compatibility note.

Next test: [#66](https://github.com/yoichiozaki/perturb/issues/66).

### Documentation states what the code does (#66)

Problem, reproduced before the change:
- **Target lists.** `SECURITY.md` once listed eight local targets, and the contract listed none; the three registries hold fifteen.
- **Stale statements.** The TypeScript `model.ts` header said facts, profiles and domains were refused. ADR 0037 and the guide called harness findings "version 3"; the harness writes `perturb.dev/v1`. Two pages said an edited baseline is refused, although a consistent edit verifies (ADR 0025). The contract said "both" where three runtimes read the vectors.
- **Walls of text.** `docs/api.md` was one page of 1,085 lines. 66 published paragraphs were longer than 1,500 characters, up to 6,797 in the contract.

Decision:
- **One guide page per task.** A script built thirteen pages under `docs/guide` from line ranges of `docs/api.md`. It asserted that every line was used exactly once, and moved every in-page link and every link from other files to the section's new page. `docs/api.md` keeps the introduction and lists the pages; the sidebar has a "Guide" group.
- **Fitness rule.** `check_target_lists` reads the Python `_TARGETS`, the C# `Register` calls and the profiles that have a simulation, and the TypeScript `TARGETS` and `PROFILED`. It compares them with `SECURITY.md` (and its count), a new sentence of the contract's command-line paragraph, and `builtInTargets` in `explore.html`.
- **Paragraph rule.** `site/check.py` measures each paragraph of the published sources (`docs/` and the files `hugo.toml` mounts), outside code fences, a link counting as its text. A blank line ends a paragraph; a heading, table row, list item or quote starts one. Long paragraphs were split at sentence boundaries, as continuation paragraphs inside list items. A comparison of the words before and after showed only the intended edits.

Evidence:
- **Fitness rule.** It passes; it fails on the documents of the 2.0 review (`SECURITY.md` "eight", the contract without a list). Its negative controls (a target missing from a registry or a document, a wrong count) are each reported.
- **Site.** `hugo --panicOnWarning` and `site/check.py` verify 103 pages (90 before), every anchor and the search index. The paragraph rule's unit checks cover a fenced paragraph, list items, table rows and a long link target.
- **Scope.** No code, record or schema changes, so there is no ADR or mutation control; the compatibility note names the moved anchors.

Next test: [#67](https://github.com/yoichiozaki/perturb/issues/67).

### Release hygiene (#67)

Problem, reproduced before the change:
- **Minors.** CI ran the core on 3.11, 3.12 and 3.13; the package named those three. In fresh environments, argparse quoted choices with `repr` on 3.11.18, 3.13.17, 3.14.11 and 3.15.3 and not on 3.12.16. It also colored errors on 3.14 under `PYTHON_COLORS` or `FORCE_COLOR`, and suggested choices on 3.15. The 50 argument tests passed on 3.12 and failed 7 on 3.15; the vectors checked exit codes only. TypeScript printed `perturb rn: error: invalid choice: 'rn'`.
- **Oracle count.** `_oracle_tests()` returned 805, a hand count that every new .NET test had to raise.
- **Versions.** Python and .NET said `1.0.0`, TypeScript `0.1.0`, after every milestone since 1.0.0.
- **JUnit.** `azure-pipelines.yml` published `artifacts/parity/*/junit.xml`; `compare.py` writes `artifacts/parity/<lang>/<definition>/<variant>/junit.xml`, so nothing matched, and broken variants hold intended failures.
- **Schemas.** A probe (every run, exploration and change set the conformance runs write, 114 documents) validated each document, then deleted each key and added an unknown one, and compared the schemas with the readers. No schema refused what a reader accepted. The explore schema accepted rows without their evidence, a design without `deadline_ms` or `max_calls`, and faults without `chance`, `start`, `end` or `limit`, all of which the readers refuse.
- **Receipt.** `cloud.py` followed the newest run of a commit. Saved runs show what that can be: a documentation run with `checks` alone and skipped placeholders (`python-versions`, `hosts (${{ matrix.os }})`), a pull request's run without macOS, and cancelled push runs with no job at all.

Decision ([ADR 0049](adr/0049-release-hygiene.md)): CI and the package name 3.11 to 3.15, and `scripts/workflows.py` requires them to agree. The Python parser prints argparse's grammar without color or suggestions and joins the choices unquoted. The .NET mutation shards compare each mutant with a baseline TRX of the unchanged tree. `fitness.py` requires one version across the three runtimes and the change log. `compare.py` collects the JUnit of runs that must pass for the pipeline. The explore schema states what its readers require. `cloud.py --receipt` proves that a run was full on every system.

Evidence:
- **Minors.** After the change, the argument tests pass on 3.11, 3.12, 3.13, 3.14 and 3.15. The whole core suite passes on 3.14.11 and 3.15.3, 1,333 tests each with deprecation warnings shown and none raised, and mypy is clean on 3.12 and 3.15. `workflows.py` passes and fails without the 3.15 classifier. Its five negative controls are a minor left out, an unquoted `3.1`, an undeclared `3.99`, a raised floor and a differing self-hosted loop.
- **Arguments.** 44 vectors; the four with `parser` check the last line of standard error in the three suites (Python 50, C# 49, TypeScript passed; TypeScript failed before). The three command lines print the same last line for `rn` and `semantic rnu`.
- **Oracle.** `_unselected` read a real TRX: no term unmatched, and a made-up term reported.
- **Versions.** `fitness.py` passes; its three negative controls (one constant raised alone, TypeScript without `-preview`, a log without a released heading) are each reported. `conformance/api.json` changes only in TypeScript's `SDK_VERSION`.
- **JUnit.** A refund probe copied three passing files; `workflows.py` fails on the old pipeline pattern.
- **Schemas.** `test_the_explore_schema_states_the_row_rules_of_the_run_schema` failed before the change and passes. It searches the reconcile (failure domains) and hold (facts) definitions, removes each row field and design default, and expects a refusal. All 114 documents still validate. Not expressible in JSON Schema: duplicate fact roles and array lengths tied to other values. `perturb.dev/v1` explorations stay valid for reports, and every reader refuses to verify them.
- **Receipt.** [`scripts/receipts.json`](../scripts/receipts.json) saves runs 52478768203 (full), 52354618513 (documentation), 52583960184 (cancelled, a pull request without macOS), 52602180894 (cancelled before any job) and 51782025350 (skipped). It also has the full run against today's plan and two edited logs. `workflows.py` requires each scope and each refusal, matched both ways. Eight mutants of the decision were caught: skipped passes, documentation counts as full, a cancelled run passes, any version, no image needed, unplanned or missing jobs allowed, and macOS left out of the plan. The live path, run against `328e242` with HEAD faked, read seven logs and refused it for the 3.14 and 3.15 jobs it predates.
- **Mutation controls.** Three new controls, each caught by hand: Python's unquoted choices, C#'s `", "` join and TypeScript's `perturb` parser for an unknown command. Python's color and suggestion switches have none: the mutation gate runs 3.12, so the 3.14 and 3.15 jobs catch them.

Next test: [#68](https://github.com/yoichiozaki/perturb/issues/68).

### What a record and a summary keep (#68)

Problem, reproduced before the change:
- **Manifest.** Of the 38 refused vectors of the new [`conformance/manifest.json`](../conformance/manifest.json), Python accepted 18: an AWS temporary key, Google, Hugging Face, Stripe, GitLab and npm tokens, an Azure storage account key, three URLs with a password and 32 hex digits under seven service keys. TypeScript failed 19 tests and C# 20.
- **Summaries.** Planting six synthetic markers ([`conformance/markers.json`](../conformance/markers.json)) found the exception's in four of twelve Python summaries: a retried request that ended Failed, a scenario exception, a handled custom fault and the harness's crashed request. pytest copies those into its log and its JUnit failure text.
- **pytest.** A parametrized test whose id held the marker wrote it into the report's folder and the JUnit property that names the report.

Decision ([ADR 0050](adr/0050-what-a-record-and-a-summary-keep.md)): the three runtimes add the same eight value patterns and the hex rule, which refuses 32 bare hex digits only under a key that contains `endpoint`, `deployment`, `resource`, `account`, `api` or `service`. A summary prints the message of an exception the core wrote (an injected signal, a latched defect of the host's use, a refused metric) and names any other by its type, with the row's error still holding it. A handler's wrong return value is not quoted. The pytest plugin drops the parameters from the folder and adds 8 hex digits of the id's digest. Findings keep the hypothesis, which is the author's definition.

Evidence:
- **Vectors.** Python's `test_privacy.py` passes 42 tests, TypeScript's `privacy.test.ts` 41 and C#'s `PrivacyTests` 41; with the old engines, models and plugin, 18 Python vectors and the marker and plugin tests, 19 TypeScript tests and 20 C# tests fail. `compare.py`'s `verify_manifest` refuses all 38 through the three command lines with exit 2, a message that names the key, and no value in the output, and accepts the 22 in one dry run (19 s locally).
- **Markers.** `conformance/markers.py` plants the markers in a run, five Infrastructure Errors (raised, a thrown string in TypeScript, a handled custom fault, a replacement that raised, `Port.defect`), an exploration, the harness (explore, write, reproduce, a crashed request, a failed control) and a parametrized pytest test with `--junitxml`. It finds none, and the hypothesis only in `finding-*` files. With the old code it found the exception in four summaries and the JUnit failure text, and the test id in the paths and the JUnit property.
- **Hosts.** `conformance/adapters.py` scanned the 2,123 files of the local host runs for the reference agent's request, prompts and order, as written, JSON-escaped and HTML-escaped: none. The 12 `transcript.json` files, the live host's conversation log, hold the order reply and are not scanned.
- **Mutation controls.** 21 Python, 20 C# and 19 TypeScript controls: each new pattern removed, the URL pattern made unmatchable, the hex rule's boundary, case, key list, key condition and value condition, each `authored=False` site, the authored check, the injected signal's mark, the metric's mark, the harness's cause and the plugin's parameter stripping. Every Python and TypeScript control was caught by hand (TypeScript on its compiled output, with the five that change symbols compiled), and 9 of the C# ones; one C# control that did not compile now inverts the check.

Residual: an authored message can quote a label the host chose, such as an operation or metric name; pytest itself writes the test id into its test case name and a failing test's arguments into its traceback.

Next test: [#69](https://github.com/yoichiozaki/perturb/issues/69).

### One wire module per runtime (#69)

Problem: each runtime's MCP and A2A adapters held identical copies of the endpoint steps, the JSON-RPC body readers and writers and the write probes, because the fitness gate let an adapter import only the core. The copies agreed only because each was mutated separately: 38 Python, 56 TypeScript and 27 C# mutation controls covered helpers with one meaning. C#'s model response reader held a third copy of the number check.

Decision ([ADR 0051](adr/0051-one-wire-module-per-runtime.md)): one internal wire module per runtime, `python/perturb/adapters/_wire.py` (35 definitions), `typescript/src/wire.ts` (35 declarations, no import) and `dotnet/Perturb/Adapters/Wire.cs` (16 members). An adapter may import it and no other adapter; the module imports only the core and the standard library. It is a move: no behavior, record or public declaration changes. `tools.py` and `agent_framework.py` keep five helpers while #98 changes `tools.py`.

Evidence:
- **Fitness.** `conformance/fitness.py` passes with the API snapshot unchanged. Its new negative controls refuse an A2A adapter importing the MCP adapter or the transport, `_wire.py` importing `httpx`, an adapter or itself, an MCP adapter importing `..semantics`, `wire.ts` importing an adapter or `openai`, `index.ts` exporting `wire.ts`, an export path for it, a C# adapter naming another adapter's type or `using static` another adapter, and `Wire.cs` naming an adapter type or reaching into the trial; it accepts an adapter that uses the wire module.
- **Tests.** Python `test_mcp.py` (18) and the agents' adapter suite (424) pass; TypeScript's `fetch`, `mcp` and `a2a` suites pass after `tsc`; C# `A2AWireTests`, `McpWireTests`, `McpToolsTests`, `ProfileTests` and `SemanticTests` (292) and the 225 proposal, rewrite and tool tests of `Perturb.Extensions.AI.Tests` pass.
- **Mutation controls.** One per helper per runtime: 21 Python, 31 TypeScript and 13 C# controls on the wire modules, with none left naming moved text. Caught by hand: 4 Python, 8 TypeScript (on the compiled output) and 4 C# (the depth, the endpoint's trailing slash and a name that is not Unicode text by the wire tests, the number's sign by the proposal tests). A C# control of `HarnessReports.cs` that #68 had left naming removed text now drops the authored cause and fails `AFailingControlNamesTheBrokenRuleOrTheException`.

Next test: [#71](https://github.com/yoichiozaki/perturb/issues/71).

### What a record registered (#71)

Problem, reproduced before the change: a reader inferred capabilities from the evidence and tied no event to the host's registrations. Renaming the operation of one `call`, `commit` or `unknown` event, or of one listed call, to `lookx` was accepted by the Python reader in 12 of 36 documents of a broken `experiments/stock/hold.json` run, 9 of 24 of a fixed `experiments/attempts/inflight.json` run and 31 of 98 of a depth-1 search of `hold.json`. `explore` took no manifest, so a search did not say which model it searched.

Decision ([ADR 0052](adr/0052-what-a-record-registered.md)): a `v3alpha1` run and exploration record `registered` after `design`, each operation's capability and each custom kind's phase in ordinal order, and it replaces `boundary.kinds`. A reader checks the shape and order, fits the design through the runtime's own validation, and holds every row (a call names a registered operation; a commit or unknown effect a registered write) and every listed call (its registered capability) to it. A `v3alpha1` host registers at most 256 operations and 64 kinds. `explore` takes a manifest in every runtime and command line, and a `v1` exploration refuses one. `pool` refuses differing registrations; `compare` and `compare-search` name what the hosts registered and recorded differently, without letting it decide the verdict and without comparing the `perturb.*` entries, which describe the SDK.

Evidence:
- **Vectors.** [`conformance/registered.json`](../conformance/registered.json): two runs and a search with their registrations, field order and rename counts, 25 cases (17 on the run, 8 on the search; 5 accepted) and three comparisons, one of which overwrites the after side's `perturb.*` entries. Python `test_registered.py` (36), C# `RegisteredTests` (36) and TypeScript `registered.test.ts` (36) pass and refuse every rename: 0 of 36, 24 and 98 accepted. The full C# suite (1,433) and the Python and TypeScript suites of attempts, boundary, search comparison and the command line pass.
- **Command lines.** `compare.py`'s new `verify_registered` (29 s locally) has the three CLIs write the same registrations, replay one another's records, refuse a sample of the renames and the 20 refused cases alike, compare two searches written by two other CLIs (`two-models` and `another-sdk`, each with the vector's lines and `changes.json`), and refuse a manifest for a `v1` exploration. `explore_all` now strips the manifest before comparing bytes, as `same_files` does for runs; `verify_search_boundary` and `verify_search_comparison` pass with it (96 s).
- **Mutation controls.** Eleven per runtime: the listed-capability rule, either half of the row rule, the unknown effect, the ordinal order, the fit, the pool rule, a changed registration, the SDK-entry filter, the operation limit and the `v1` manifest refusal. Every one was caught by hand in every runtime (TypeScript on its compiled output). Retargeted to moved text: Python's baseline and `explore` stop-file controls, C#'s baseline, record field order, `explore` arguments and 64-kind controls, and TypeScript's baseline, manifest order and `explore` arguments controls. The profile-rule controls became the row rule's, and the committed-check inference controls are gone with the inference. A Python harness control that #68 had left naming removed text is gone; #68's own control covers that line. `RegisteredTests` joined the C# oracle and `test_registered.py` the Python core suite.
- **API.** `conformance/api.json` adds the registrations and manifests and drops `Boundary.kinds` in the three runtimes.

Residual: an agent renamed alike in every event, a read that nothing shows registered as a call in a run, and an unused operation or kind still verify; the contract says so. The harness writes `v1` and takes no manifest until [#72](https://github.com/yoichiozaki/perturb/issues/72).

Next test: [#72](https://github.com/yoichiozaki/perturb/issues/72).

### SimLedger and ReplicaView (#92)

Delegated to the Copilot coding agent and merged from pull request [#99](https://github.com/yoichiozaki/perturb/pull/99) as `dd36914`; its description predates the implementation, so this section and the change log entry were written from the merged code.

Problem: chaos tests kept state in a dictionary, which answers a status read with the write that just lost its reply. Replica lag, a missing idempotency key and a lost update stay hidden: the broken agent sees the refund and never retries.

Decision: host-side library code with no engine, record or contract change, in `python/perturb/sim.py`, `dotnet/Perturb/SimLedger.cs` and `typescript/src/sim.ts`. A `SimLedger` is made inside each arm from its session or trial and keeps only local state. Posts and reversals are writes and replica reads are reads through the session's own operation hooks; a live key with the same payload replays its entry without a commit, another payload raises `IdempotencyConflict`, a stale `expected_revision` raises `RevisionConflict`, and keys expire on the virtual clock at `committed_at + key_ttl_ms`. `ReplicaView` shows posts and reversals committed at or before `now - lag_ms`. The ledger reports `post`, `reversal` and seal facts, with integer slots bounded before dispatch. `conformance/fitness.py` places TypeScript's `sim` above the engine.

Evidence:
- **Vectors.** [`conformance/sim-ledger.json`](../conformance/sim-ledger.json): the `refund` definition, three variants (`broken` violates, `fixed` passes, `dict` passes and is the negative control that hides the double refund) and three ledger histories. Python `test_sim.py` (9), C# `SimLedgerTests` (9) and TypeScript `sim.test.ts` (9) pass.
- **Mutation controls.** Five per runtime: a replay that commits, a replay that ignores the actor, a revision check skipped with a key, a replica without lag, and a key that lives one millisecond too long. All fifteen were caught by hand after the merge (TypeScript on its compiled output). `SimLedgerTests` joined the C# oracle.
- **API.** `conformance/api.json` adds the six names in each runtime; [`docs/api.md`](api.md#simledger-and-replicaview) documents them with the exit test's scenario.

Next test: the hosted CI of the next push, which holds `dd36914`.

### Semantic search run budgets (#64)

Delegated to the Copilot coding agent and merged from pull request [#101](https://github.com/yoichiozaki/perturb/pull/101) as `cf73ca3`; this section and the change log entry were written from the merged code.

Problem: the C# reader of a `v2` semantic search counted whitespace inside each embedded run toward the run's 4 MiB limit; Python and TypeScript measured compact JSON. A search that Python wrote with indented runs could be refused by C# alone.

Decision ([ADR 0044](adr/0044-semantic-search-run-budget.md)): every reader checks the search's original bytes against its outer limits before decoding, then measures each embedded run as compact JSON with ASCII escapes. A standalone run keeps its raw-byte limits. No record field or public declaration changes.

Evidence:
- **Vectors.** [`conformance/semantic-search-budgets.json`](../conformance/semantic-search-budgets.json) states the run limit, the search limit, 4 MiB of padding and a non-ASCII count. Python `test_evidence.py`, C# `EvidenceTests.SearchRunBudgetIgnoresWhitespaceButNotOuterBytes` and TypeScript `envelope.test.ts` read them; `compare.py` has the three command lines accept a padded search and refuse an oversized run and an oversized search.
- **Mutation controls.** One Python and one C# (measuring the raw run instead of its compact form); both caught by hand after the merge. `SearchRunBudgetIgnoresWhitespaceButNotOuterBytes` joined the C# oracle.

Next test: the hosted CI of the next push, which holds `cf73ca3`.

### Goals that judge only controls (#72, part 1)

Problem: the attach harness compiles each goal, a rule only controls must meet, to an `evaluator` check. Evaluator checks are `v1` only and readers accept their verdicts on the host's word, so the harness's searches stayed `v1`, which `verify-search` and `compare-search` refuse. A goal written as a plain `min` check judges every arm: on the refund target with every refund call failing, both agents give up safely with no refund, and `min refunds 1` reported a violation in both.

Decision ([ADR 0053](adr/0053-checks-that-judge-only-controls.md)): a `v3alpha1` `min` or `max` check may state `"arm": "control"`, after `limit`. In a treatment it holds whatever the metrics are; in a control it is the check it states. No other value, no other kind and no `v1` definition takes it. One line in each runtime's check judge (`_check`, `Runner.Evaluate`, `check`) decides it, and every reader shares that judge.

Evidence:
- **Vectors.** [`conformance/goals.json`](../conformance/goals.json): six runs (a goal met, unmeasured under the fault, an invariant broken under the fault, a goal missed, a goal bound exceeded, a goal unmeasured in the control), four forgeries (a treatment judged by a goal, `arm` dropped, added or changed in the design) and nine refused definitions, which the schema refuses too. Python `test_goals.py`, C# `GoalsTests` and TypeScript `goals.test.ts` (20 each) pass.
- **Command lines.** `compare.py`'s new `verify_goals` runs the refund definition with the goal (both variants pass) and with the same bound in every arm (both report a violation) in the three command lines: the same dry run, which prints `"arm": "control"`, the same files, every record replayed by all three, and a `v1` definition with a goal refused with exit 2.
- **Mutation controls.** Three per runtime (the treatment rule, the value, the `v1` refusal) and TypeScript's serialization; all ten caught by hand (TypeScript on its compiled output). `GoalsTests` joined the C# oracle and `test_goals.py` the Python core suite.
- **API.** `conformance/api.json` adds `arm` to the check in each runtime.

Next test: `alone` operations in a search, the second part of #72.

### Operations tried alone (#72, part 2)

Problem: the attach harness ran two searches, called stages. The first tried every fault alone, at depth 1; the second combined the tools' faults with what was left of the budget. Each stage had its own control, budget and boundary, and nothing in either record tied them together. A search that simply skipped some combinations would look complete to a reader while it had not tried them.

Decision ([ADR 0054](adr/0054-operations-tried-alone.md)): `explore(..., alone=)`, `ExploreAsync(..., alone:)`, `explore(..., { alone })` and `perturb explore --alone OP` take registered operations. `_Search`, `Runner.Search` and `Search` place a fault on such an operation only on the empty prefix, and count, rather than propose, a set that adds one to a prefix after the fit check. `grows` and the readers' `extends` refuse to extend a candidate that holds one. `boundary.alone` and `omitted.alone` state both, and the readers replay with the stated list after checking that it holds registered names, each once, in ordinal order. The size reserve grew to fourteen counts.

Evidence:
- **Vectors.** [`conformance/boundary.json`](../conformance/boundary.json) gains the searches `alone` (`inflight` at depth 2, `refund_status` alone: the same 24 candidates, 12 sets moved from `superset` to `omitted.alone`) and `hold-alone` (`hold` at depth 2, `stock` alone: 22 candidates instead of 55, 12 in `omitted.alone`). It also gains ten forgeries: the list dropped, claimed, unregistered, repeated, out of order, not a list or missing, and the count understated, missing or called supersets. The out-of-order and repeated forgeries replay to the same counts, so only the list check refuses them. Every earlier case states `"alone": 0`. Python, C# and TypeScript pass all 71 cases. A new test in each suite checks that no combined candidate holds a `stock` fault, that the single faults are the same as without it, and, as the negative control, that the same search without `alone` combines `stock`. Another refuses an unregistered name and any name in a `v1` search.
- **Command lines.** `verify_search_boundary` passes `--alone` for each search that names operations. It requires the same lines and bytes from the three command lines, an omitted line that ends with `, 12 combining a fault on stock with another`, and exit 2 for an unregistered name or a `v1` search, with no `explore.json` written. `explore.html` states the count through a new `boundaryText` function, which `explore-page.test.ts` checks with and without `alone`.
- **Mutation controls.** Eight per runtime (the growth rule, the proposal rule, the replay's growth rule, the order and registration checks, the `v1` refusal, the unregistered refusal and the size reserve) and one in the shared page; all 25 caught by hand.
- **API.** `conformance/api.json` adds `alone` to each runtime's explore entry point and `alone` and `combined` to `Boundary`.

Next test: explore's `junit.xml` and compare-search's `changes.html`, the third part of #72.

### Search reports (#72, part 3)

Problem: a CI job that published test results saw nothing of a search: `explore` wrote no JUnit file, so a finding showed only as an exit code, and an incomplete search looked the same as a clean one. `compare-search` wrote `changes.xml` but no page a reviewer could read without the command line. The attach harness wrote a `junit.xml` per stage, which part 4 removes with the stages.

Decision ([ADR 0055](adr/0055-search-reports.md)): the exploration writers of the three runtimes add `junit.xml`. Its testcase `search` fails when the control failed and is an error when the search cannot vouch for what it did not find, with one reason per cause in a fixed order: the control did not pass; no candidate ran, or every one changed nothing; the size, or the budget or a stop, ended it; candidates did not finish. Each finding is a failed testcase named by its exact faults, whose message names its `finding-N.json` and whose text holds its issues. The comparison writers add `changes.html` from a shared template whose script draws `changes.json`, embedded with `<` escaped, as the command line's lines. `changes.html` joins the derived files every writer removes, and a harness stage folder may hold `junit.xml`.

Evidence:
- **Suites.** Each runtime has three tests: a finding per failed testcase; an error per incomplete cause (cut, sized, stalled, empty, ineffective-only, a failing control), with a negative-control loop over the passed and violation verdicts; and the page embedding the document it states. The reuse tests assert that `changes.html` is removed.
- **Page.** `changes-page.test.ts` runs the template's script in a VM over nine real comparisons, including a registered and a manifest change. It requires the page's lines to equal `searchLines` and every section to appear at least once, and, as the negative control, a regression and a repair to draw different lines. The CSP test of each runtime covers the template's hashes.
- **Command lines.** `conformance/compare.py` parses every `junit.xml` that `explore_all` reads: its failure messages are `violation` for a failed control and then `finding-N.json` in order, it fails iff the verdict is violation, and it holds an error iff the verdict is incomplete. `verify_search_comparison` requires `changes.html` to embed `changes.json`. Run locally with the three command lines on the inflight and refund-gate definitions, including a cut search: the same bytes in 320 s.
- **Mutation controls.** Ten Python, ten C#, nine TypeScript in `report.ts` and five in the shared page; all 34 caught by hand.
- **API.** No public API changes; `conformance/api.json` is unchanged.

Next test: the harness's single search per case, the fourth part of #72.

### Harness cases and one search (#72, part 4)

Problem: the attach harness explored a request in two `v1` stages, each with its own control, budget and boundary, because a goal compiled to an `evaluator` check that only `v1` has. No reader could re-verify a harness search and `compare-search` refused one, so the pull-request gate could not run on an existing agent. A product's several requests needed one harness each or a loop of the host's own, a tool of a second agent was recorded under the harness's agent, and the harness took no manifest.

Decision ([ADR 0056](adr/0056-harness-cases.md)): `explore(prompt)` (`ExploreAsync`) runs one `v3alpha1` exploration that names the seams in `alone`; goals are `min` checks with `"arm": "control"` (part 1), so every definition the harness writes is `v3alpha1`. `case(name, prompt)` states business cases, and `explore()` without a prompt runs one search per case, each with the whole budget, into a folder of its name, claimed before any is written. `Tool.agent`, `wire_tools(..., agent=)` and `wiring.Tool(..., agent:)` record a tool's calls under its agent. `attach(..., manifest=)` and `HarnessOptions.Manifest` label every record. `Stage`, `Search.stages`/`Stages` and `Search.skipped`/`Skipped` are gone, and `Wiring.faulted` no longer depends on a stage.

Evidence:
- **Suites.** The stage tests of `test_harness.py` and `HarnessTests.cs` are replaced by mirrored tests: a seam tried only alone while the tools combine; a budget that runs out names its pending candidates; each case is its own search with its own budget and folder, a case's failed control stops only its own search, a folder of cases holds no evidence of its own, and case names are validated; a tool of another agent is shown and faulted by its agent; the manifest labels every record; a varied call is counted once; an adapter wraps its seam in every arm but not while discovering; and a `v1` finding with an `evaluator` goal is a drift that reproduces with `historical=True`. Python has 62 harness tests and C# 61.
- **Reference application A.** The three policies find what the stages found: 17 findings in 4 groups (naive), 3 in 1 (guarded), none (enforced), byte for byte the same summaries in Python and C#, with 136, 155 and 155 candidates; the goldens differ from the stage goldens only in the model steps of combined findings and the one-line footer. A new test in each language compares the searches: naive to guarded passes with 17 fixed, 3 masked and none new, guarded to naive is a violation with 17 new and 3 unresolved, and enforced against itself is empty. Each suite explores each policy once and shares the search between its tests: 576 s for Python and 79 s for C# on the workstation.
- **Command lines.** `conformance/adapters.py` writes the reference searches of both suites to one folder and runs the Python, C# and TypeScript command lines on them: `verify-search` on the six searches with the same lines from each, and `compare-search` on eight pairs, including a Python naive search against a C# guarded one (exit 0) and back (exit 1). Locally: "reference searches: 6 verified and 8 policy changes compared in three command lines". The `adapter-tests` job therefore sets up Node.js and builds the TypeScript command line.
- **Mutation controls.** The eight Python and seven C# stage controls are replaced by 23 Python and 22 C# controls on the search (seams alone, the manifest of runs and searches, the goal's arm, faulting only outside discovery, the pending count, the footer), the cases (their folders, the claim, the refused evidence, case-insensitive and device names, their findings, verdict and reproduce paths) and the agents (the label, the recorded caller, the offered agent, the capability row and the trigger). All were caught by hand; the scan of all 1,368 Python, C# and TypeScript core controls finds every target exactly once.
- **API.** See `conformance/api.json`: Python and C# lose `Stage` and gain the case, manifest and agent members listed in [compatibility](compatibility.md#harness-cases-and-one-search-1190).

Next test: the hosted CI of this push, whose `adapter-tests` job runs the command-line comparison for the first time; then #73.

CI: push run [52723295011](https://github.com/yoichiozaki/perturb/actions/runs/52723295011) of `5e44ad5` failed the Python, C# and adapter mutation gates on every system on three survivors; its other jobs passed, `adapter-tests` among them, except macOS `adapter-mutations-compare`, which no hosted runner took. The fix:
- The Python and C# controls that also judge a `v1` goal's evaluator in the treatment survived: the lost reply commits the charge, so the treatment met the goal anyway. `test_a_v1_finding_reproduces_only_as_saved` and `AV1FindingReproducesOnlyAsSaved` now also replay the finding with a `timeout`, which never dispatches: the fixed agent leaves the order uncharged and passes, and fails under either control.
- The Python `wire_model` and C# `ModelWiring` controls that test "not discovering" instead of `faulted` were equivalent once `Wiring.faulted` stopped depending on a stage. Each now wraps the model while discovering too, which has no session or trial to fault with; 4 adapter tests fail in each language. The two documents no longer mention a stage.

Next test: the push run of that fix, with every mutation gate passing; then #72 closes.

### A host command line, a gate action and a scaffold (#73)

Problem: the attach harness was an API only. A team that wanted to search its agent in CI wrote its own arguments, folders, exit codes and baseline comparison; a search had no time limit or outside stop, so a job that hit its limit lost it; and `compare-search` took one search, while a harness of cases writes one per case.

Decision ([ADR 0057](adr/0057-host-command-line.md)): the team's program hands its harness to `perturb.host.main(factory, variants=...)` or `PerturbHost.RunAsync(args, factory, variants)`, which give `capabilities`, `explore`, `accept --baseline`, `gate --baseline` and `reproduce` with the command line's grammar and exit codes; nothing is loaded by name. `explore` takes `cases`, `stop`, `minutes`, `manifest` and `progress`. `.github/actions/gate` runs the gate, uploads its folder and fails the step with its code. `perturb init --agent` writes a toy refund agent with `main` and `broken` variants and its host: `plain`, `agent-framework`, `openai-agents` and `langgraph` in Python, `plain` and `extensions-ai` in C#. The C# argument reader moved into the core so the host shares it. The TypeScript host waits for the TypeScript harness (#89), and the reference hosts in `integrations/agents` keep their own command lines, which run shared experiment files across frameworks rather than a harness.

Evidence:
- **Vectors.** [`conformance/host.json`](../conformance/host.json) holds 20 argument cases that `test_host.py` and `HostTests.cs` read; no case writes a file. Mirrored tests cover a folder per case with a progress line every ten candidates, named cases with a manifest and a time budget, accepting a search with findings, refusing an incomplete or stopped search (exit 3) and a failed control (exit 1), the gate's comparison lines, folders and job summary, a baseline that misses a case or holds an unknown case or evidence of its own, a repeated `--case` compared once, `reproduce` of `<case>-finding-N` and a definition over 64 KiB, and the variants' validation.
- **Harness.** `explore` reports progress per recorded candidate, merges its manifest over the harness's, ends incomplete on a stop or a time budget, and says a control that a stop ended was stopped. The time budget is above 0 and at most 1,440 minutes in both languages. C# keeps the 1.x `ExploreAsync` signature as an overload; a test calls it with the token by position.
- **Scaffold.** `perturb init --agent` writes every template, refuses to overwrite and writes nothing when one file exists; C# also refuses a folder with a `.cs` or `.csproj`. On the workstation, the Python plain host and the C# plain host built against a local feed printed the same bytes for `capabilities`, `explore`, `accept`, `gate`, the broken gate and `reproduce`, with exit codes 0, 0, 0, 0, 1 and 1; the C# `extensions-ai` host explored 38 candidates and failed only the broken gate. In the agents', OpenAI Agents and LangGraph environments, each framework's scaffold passed `mypy --strict`, `accept`, `gate` and the broken gate in 20 to 26 s. `conformance/install.py` and `conformance/adapters.py` now run these from the installed packages.
- **Action.** The gate step's script, run in Git Bash on the scaffold, wrote `code=0` for the main variant and `code=1` for the broken one. The `checks` job runs the action on a scaffolded host and requires the broken step to fail with code 1. `scripts/workflows.py` refuses an unpinned `uses`; a probe with `actions/checkout@v4` was refused.
- **Negative control.** `perturb explore` refuses a definition whose target is not built in, exit 2 with nothing written, in a new Python and C# test.
- **Mutation controls.** 18 Python, 19 C# and 1 TypeScript controls on the host (the progress interval, accept's completeness and its failed-control code, the three baseline checks, the repeated case, the summary title, the finding's case, the 64 KiB bound, the host's minutes range), the scaffold's refusals and the harness (its time budget range and deadline, the named cases, the manifest merge, the stopped message, the core's progress call). All were caught by hand. Two older controls on the search's manifest now target `labels`, and the scan of all 1,406 Python, C# and TypeScript core controls finds every target exactly once.
- **API.** See `conformance/api.json` and [compatibility](compatibility.md#a-host-command-line-1190).

Next test: the hosted CI of this push, whose `checks` job runs the gate action for the first time and whose `install.py` runs both scaffolds from the packages; then #73 closes and #74 starts.

### Room for v3 records: 128 MiB with a 90% gate (#74)

Problem: the densest `v3alpha1` record a run can write took 93.2 MiB of the 96 MiB every reader accepted, about 7 bytes per event below it, while the 2.0 milestones add fields to `v3` records; `limits.py` only failed a record already past the limit and covered Python and .NET, not TypeScript.

Decision ([ADR 0058](adr/0058-record-limit.md)): every reader reads at most 128 MiB of a record and, after decoding, refuses a record over 96 MiB that is not `v3alpha1`; `explore.json`, which is only `v3alpha1`, takes 128 MiB, and a `v3alpha1` search stops there. `RECORD_LIMIT`, `Run.ByteLimit` and `Exploration.ByteLimit` are 128 MiB; `V1_RECORD_LIMIT` and `Run.V1ByteLimit` are 96 MiB, and TypeScript's search limit now derives from `RECORD_LIMIT` instead of repeating it. `typescript/bench/large.ts` writes and reads the same two records as `benchmarks/large.py` and `dotnet/Bench large`, which now state their version's limit. `limits.py` runs all three, has each read the next one's record, requires equal records and one stated limit, and fails a record over 90% of its limit.

Evidence:
- **Readers.** New tests in the three runtimes pad a small `v1` record and a small `v3alpha1` record with spaces to exactly their limits, which every reader accepts, and to one byte more, which every reader refuses with its message; the same for a `v3alpha1` `explore.json` at 128 MiB. Before the change the `v3alpha1` cases fail in every runtime. Together they take about 3 s in Python and under 1 s in C#.
- **Benchmarks.** At 2 trials instead of 100, `typescript/bench/large.ts` and `benchmarks/large.py` wrote equal `v1` and `v3alpha1` records apart from the manifest (8,190 and 8,192 events), and TypeScript read Python's records, Python TypeScript's and .NET TypeScript's `v1` record. The full-size records run only in the hosted `checks` job.
- **The gate.** With stubbed measurements, `limits()` passed records at 89% of their limit and refused them at 91% ("over 90% of the readers' limit") and at 101% ("a record its readers refuse").
- **Mutation controls.** Two Python, three C# and two TypeScript: the 128 MiB limit back at 96 MiB, the `v1` rule using the larger limit, and C#'s separate exploration bound at the `v1` limit. All seven were caught by hand, and the scan of all 1,441 core controls finds every target exactly once.
- **API.** See `conformance/api.json` and [compatibility](compatibility.md#a-128-mib-limit-for-v3-records-1190).

Open: `conformance/soak.py` still measures Python and .NET only. Next test: the hosted `checks` job's `limits.py`, where the densest `v3alpha1` record must take about 73% of its limit in all three runtimes and TypeScript must read it within 2 GiB.

### SDK cause chains: measured and kept as a limit (#75)

Question: an injected HTTP fault reaches the scenario as the SDK's own exception, such as `RateLimitError`, and an arm that lets it escape is an Infrastructure Error ([known limitations](known-limitations.md)). #75 proposed that adapters register what they hand the client and that the classifier follow explicit causes (`__cause__`, `InnerException`, `cause`) and an exception's `response` attribute to it, by identity. Its kill criterion: if the OpenAI and MCP clients of the three runtimes expose the cause in fewer than five of the six cases, keep the limit.

Method: in a `v3alpha1` arm, a recording wrapper sat between each client and Perturb's adapter (`FaultTransport`, `FaultHttpHandler` and `faultFetch` for the model; the MCP `WireTransport`, `McpWireHandler` and `wireFetch` for a tool call to a local server) and kept every response and exception it passed up. The escaped exception's explicit causes and `response` were then compared with those objects by identity. SDKs: Python `openai` 3.72.0 and `mcp` 2.3.0 (`integrations/agents/requirements.lock`), .NET `OpenAI` 2.15.0 and `ModelContextProtocol.Core` 2.4.1, Node.js `openai` 7.80.0 and `@modelcontextprotocol/sdk` 1.32.3.

| Client | A status Perturb made up (`rate_limit`, `overloaded`; MCP `fail`, `session_lost`) | An exception Perturb raised (`timeout`; MCP `response_loss`) |
|---|---|---|
| Python OpenAI | No. `RateLimitError` is raised `from None`, and its `response` is a copy that `_error_response` makes so the error does not keep the credentials; only the implicit `__context__` reaches the original. | `APITimeoutError` has the raised `ReadTimeout` as `__cause__`. |
| .NET OpenAI | No. `ClientResultException` has no inner exception, and `GetRawResponse()` is the pipeline's own wrapper, not the `HttpResponseMessage`. | With retries off, the raised `TaskCanceledException` escapes itself; with them, an `AggregateException` of the attempts' `TaskCanceledException`s ([AdapterTests](../dotnet/Perturb.Extensions.AI.Tests/AdapterTests.cs)). |
| Node.js OpenAI | No. `RateLimitError` keeps the status and headers but no response and no `cause`. | `APIConnectionTimeoutError` has the raised `DOMException` as `cause`. |
| Python MCP | No. `MCPError` has neither cause nor response. | An exception group whose only leaf is the raised `ReadTimeout` or `RemoteProtocolError`, which is already the signal. |
| .NET MCP | No. `HttpRequestException` from `EnsureSuccessStatusCode` has no inner exception. | The raised exception escapes itself. |
| Node.js MCP | No. `StreamableHTTPError` keeps the status code but no `cause`. | The raised `DOMException` or `TypeError` escapes itself. |

Decision: none of the six clients exposes the response Perturb made up, the case the issue names, so the criterion holds and the limit stays; nothing changed in the contract or the SDKs. Following causes would help only when a model fault raises: there the three MCP clients, and the .NET OpenAI client with its retries off, let the signal itself escape, which [#47](https://github.com/yoichiozaki/perturb/issues/47) classifies, and the Python and Node.js OpenAI clients wrap it with an explicit cause. The measurement used scratch programs outside the repository, removed afterwards. Next test: if a pinned SDK changes, repeat it with the same wrappers before reopening the question.

### A crash on the fault is a failure in v3 statistics (#79)

Problem: a treatment whose agent let the injected signal escape ends with the single issue `unhandled`, and the statistics left it out as not evaluable, while the search counted the same crash as a failure. A variant whose treatments crashed instead of violating a check therefore compared as `improved` over 2 surviving treatments, with only an `attrition` warning.

Decision ([ADR 0060](adr/0060-crashes-count-in-v3-statistics.md)): in `perturb.dev/v3alpha1`, a treatment whose issues are exactly `["unhandled"]` is evaluable and failed when every rule of the design has an `inject` event whose exposure is absent or `applied`, the test the search's `missed` already uses. A crash that a rule never reached stays out, and `v1` records keep their numbers. One predicate per runtime (`_evaluable` in `engine.py`, `Statistics.Evaluable`, `evaluable` in `engine.ts`) feeds `stats.json`, the paired comparison, `pool.json` and the run's `assurance`; the HTML report's `eligible` follows it. The issue's acceptance text says "20 failures of 20 on both sides", but its own example has the two non-crashing treatments pass, so the vector reads 20 of 20 against 18 of 20, `no_detectable_change`.

Evidence:
- **Vectors.** The `crashes` section of [`conformance/sampling.json`](../conformance/sampling.json) runs one definition, 20 trials that violate the check against 18 that crash and 2 that pass, in four cases: `v3alpha1` (`[20, 20]` against `[20, 18]`, Newcombe, `no_detectable_change`, 20 pairs, no warning), the same under `v1` (`[2, 0]`, `improved` with `attrition`), a second rule the crash never reached (as `v1`) and declared independent sampling (assurance 18 of 20 failed, `violation`). Python, C# and TypeScript run all four, read the record back and, in TypeScript, the report's `eligible` too.
- **Failing first.** With the source change removed, the `v3alpha1` and tolerance cases fail in every runtime and the `v1` and skipped-rule cases still pass.
- **Mutation controls.** Six Python, six C# and seven TypeScript, one of them on the report template, were caught by hand; a scan of the 377 controls on the changed files finds every target exactly once.
- **API.** None changes; see [compatibility](compatibility.md#a-crash-on-the-fault-is-a-failure-in-v3-statistics-1190).

Next test: the hosted CI of this push; then #76.

### Failures that last in the search (#76)

Problem: the search failed each call once, so an agent that retries for ever passed every candidate, and on `experiments/domains/reconcile.json` the broken and the fixed agent got the same search (23 of 29 eligible sets, four findings each): the definition's outage, which tells them apart, was never placed.

Decision ([ADR 0061](adr/0061-failures-that-last-in-the-search.md)): in `perturb.dev/v3alpha1`, after all other effects at each site, the search places each `fail` or `timeout` rule that names no invocation and has a `limit` above 1 as a failure that lasts from that call (`{"operation", "kind", "agent", "start", "limit"}`), and each `outage` rule from each call into its domain with the rule's `limit`, `ms` and `until`. A first version placed a lasting failure at every call and an endless outage of every domain, as the issue proposed; it failed every `require` and `min` check of the fixed agents too, so only rules the definition names are placed. Sites record `ordinal`, the call's number when every arm made it at the same one, else 0, and both effects need a positive one. Exposures count treatment rows (applied, else unknown, else ineffective). A failure that lasts contains the single fail at its call, so the search skips it when that fail is a finding, and `compare-search` takes a later finding of it as masked by that fail, found through the earlier `boundary.calls` after the same faults. The issue expected the outage from call 2; call 2 is `notify`, outside payments, so the search places it from call 3, which fails the same calls. Call budgets (`experiments/budget/search-down.json`) are #77.

Evidence:
- **Exit test.** At depth 2 the broken agent's search runs 35 of 41 eligible sets with 7 findings; finding 5 is `response_loss on issue_refund #1 by agent then outage of payments from call 3 for 30000 ms` (`check-2`). The fixed agent's search runs that set and passes it. Its other findings, such as a failed `notify`, still exit 1. At depth 1 the fixed agent's only outage starts at call 1. The Python, C# and TypeScript documents are identical apart from the manifest, the command lines print the same text, and each reader verifies each other runtime's search; `verify_outage` in `conformance/compare.py` asserts all of it.
- **Negative control.** Without the outage rule the two agents' searches are equal again, candidate for candidate: 23 of 29 sets and four findings each. A `v1` definition places only single faults.
- **Vectors.** [`conformance/boundary.json`](../conformance/boundary.json) gains six searches, six accepted cases (outages from each call, an unnamed agent, containment, exposures per treatment row, one placement per treatment, an outage of a domain tried alone) and nine forgeries (ordinal changed, missing or past the calls, an outage's start, limit or duration changed, a lasting failure's limit changed or written as an exact fault, a contained fail left out of the count), read by the three suites.
- **Failing first.** Probe tests in the three runtimes (`test_a_failure_that_lasts_starts_only_where_every_arm_made_the_call` and its twins) and the outage placement tests failed before the change; the varied case lists `tell` with ordinal 0 and places no lasting failure, and a `v1` run places only exact faults. Two comparison tests in each runtime, a lasting failure first and after a failed look, reported the finding as `new` before the `compare-search` fix; their negative control, an earlier agent that listed its tell at call 2, still reports it as `new`.
- **Parity found on the way.** Python's comparison numbered a repeated fault set by its last candidate, C# and TypeScript by its first; all three now use the first.
- **Mutation controls.** 19 Python, 18 C# and 20 TypeScript controls for #76, three of each on the comparison, were caught by hand. A scan of all 1,377 core controls finds every target exactly once, after retargeting 18 that the change rewrote.
- **API.** `SearchedCall` gains `ordinal` after `invocation` in the three runtimes; see [compatibility](compatibility.md#failures-that-last-in-the-search-1190).

Next test: the hosted CI of this push; then #77.

### Malformed calls to fixtured Python tools (#60)

Problem: with a read fixture, `instrument` bound a tool's arguments before `session.read`, so a model's call with wrong arguments raised `TypeError` before the call was recorded and no `fail` or `timeout` rule applied; C# and TypeScript recorded it.

Decision: the coding agent (pull request #98, merged as `5385920`) binds the arguments inside the replacement. An invalid call is recorded and takes injected faults; when a replacement is selected the tool runs and raises its own error, and the fixture is not called. Python only, as the issue states.

Evidence: `test_a_bad_argument_is_observed_with_and_without_a_fixture` (with and without a fixture, for `fail` and `timeout`) and `test_a_bad_argument_on_replacement_raises_the_tool_error` check the call and injection events; three of the five cases failed before the change. Two Python mutation controls, binding before the read and swallowing the tool's error, are in `conformance/mutations.py`. The pull request's last hosted run passed every job, both `mutations-python` shards included, so both controls were caught; the push run of `35e85fb` holds the merge.

### Call budgets (#77)

Problem: with the search service down, an agent that retries for ever reached the call cap, which ended its arm `Aborted ["aborted"]` and the run `incomplete` (exit 3) before any check was evaluated. The loop is the defect, but it looked like a stopped run, and a metric could not state the bound because an aborted arm has none: with the bound stated as `max retries 3` ([`search-down-v1.json`](../experiments/budget/search-down-v1.json)) the broken agent exits 3 and `explore --depth 3` passes it in 14 of 14 candidates.

Decision ([ADR 0062](adr/0062-call-budgets.md)): a `perturb.dev/v3alpha1` check `{"kind": "calls", "operation", "max", "agent"?}` counts the recorded calls of a registered operation, `max` from 0 to 256. When the call cap stops an arm, no host defect latched and a `calls` check is already broken, the row is `Failed` with the broken checks' `check-N` and then `exhausted`, without metrics, facts or decisions, and the run goes on. Readers hold such a row to the cap (`max_calls` calls or more than 2,028 events) and recompute its broken checks; the search and the statistics count it as a failure when every rule applied, as a crash since #79. The Python and C# harnesses state a budget with `limit` / `Limit`; TypeScript has no harness. The issue's `retries` is the searches after the first, so `max retries 3` allows four searches, which is why the `v1` negative control passes at depth 3.

Evidence:
- **Exit test.** `perturb run experiments/budget/search-down.json --variant broken` exits 1 with `Failed ["check-1", "exhausted"]` after 64 calls; `--variant fixed` tries three times, escalates and exits 0. At depth 1 the broken agent's search has one finding, `fail on search from call 1 by agent: check-1 exhausted`, in 3 of 3 sets, and at depth 2 three in 9; the fixed agent passes 9 of 9 at depth 2 and 21 of 21 at depth 3. `verify_budgets` in `conformance/compare.py` checks both definitions across the three command lines.
- **Negative controls.** The same loop without a `calls` check stays `Aborted` and out of the statistics; a host defect latched in the arm keeps it `Aborted`; a `calls` check on another agent's calls is not broken, so that arm stays `Aborted` too.
- **Vectors.** [`conformance/budgets.json`](../conformance/budgets.json) holds canonical forms, 12 refused definitions, an unregistered operation, 7 runs and 14 forged records, which the three suites read. Three forgeries also flip the verdict, so a reader that dropped a rule would not refuse them for the verdict alone.
- **Mutation controls.** 25 Python, 24 C# and 21 TypeScript controls were caught by hand. Two were dropped as untestable here: Python's exclusion of an exhausted row from the decisions, which a row stopped by the cap never reaches, and the TypeScript reader's `ended` for an exhausted row, which only a custom handler left unresolved by the cap would need; the code stays in all three runtimes. A scan of all core controls finds every target exactly once, after retargeting seven that the change rewrote.
- **API.** See [compatibility](compatibility.md#call-budgets-1200).

Next test: the hosted CI of this push; then #78. Run [52785322166](https://github.com/yoichiozaki/perturb/actions/runs/52785322166) failed every C# mutation shard at the baseline: `BudgetTests` read `conformance/budgets.json` and the two search-down definitions, which the C# mutation worker does not copy into its scratch tree unless they are listed. They are listed with #78's files; the hand checks had mutated the sources in place, where every file is present.

### Reconciled facts (#78)

Problem: when the refund tool fails, an agent can post the refund through a general tool that reaches the same ledger, here `run_script`. The ledger holds one refund, a `count` of refunds is 1 and the metric is right, so no check could tell that no refund tool made it: with the bound stated as `min refunds 1` and `max refunds 1` ([`other-tool-v1.json`](../experiments/attempts/other-tool-v1.json)) both agents exit 0.

Decision ([ADR 0063](adr/0063-reconciled-facts.md)): a `perturb.dev/v3alpha1` fact names the call whose operation reported it. `call` is the `seq` of that call event, or 0 outside every operation or after the operation returned; the runtime records it, and a host fact that states one is a host defect. Readers require the call at or before the anchor and, in the replay, a call that could still run there: a call runs until its own commit or unknown effect or another call's event, unless it deferred, which over-approximates the runtime because the arm lock is held for all of a call but a deferral's wait. A check `{"kind": "reconciled", "role", "operation", "closed"?}` on a registered write ties the facts of the role to the commits of the write one to one: `unobserved`, `foreign` and `uncommitted` fail at the fact, `unposted` fails at the seal once the history is closed, and an open history or an `unknown` effect leaves it undecided. Semantic profiles receive facts without calls, and `v2` records name none.

Evidence:
- **Exit test.** `perturb run experiments/attempts/other-tool.json --variant broken` exits 1 with `foreign at fact 1 (refund)` in every treatment; `--variant fixed`, which retries the refund tool with an idempotency key, exits 0; `other-tool-v1.json` exits 0 for both. At depth 1 the broken agent's search finds three faults on `issue_refund` (fail, timeout, response_loss), all `foreign`, and the fixed agent passes. `verify_reconciled` in `conformance/compare.py` checks the exit codes, the records, the replays, the forgeries and the searches across the three command lines.
- **Negative controls.** A task spawned inside a call names it only while the call runs and none after it returned, which the check fails as `unobserved`; a handler that fails its call and a deferred call name their calls; a host-stated call ends the arm as Infrastructure Error; a `v2` tape refuses a fact with a call.
- **Vectors.** [`conformance/reconciled.json`](../conformance/reconciled.json) holds canonical forms, 12 refused definitions, 3 unrunnable ones, 21 operator cases, 4 runs and 17 forged records, which the three suites read. One forgery, a refund moved outside every call with its decision rewritten to `unobserved`, keeps the verdict and is accepted: readers cannot tell a fact the system never held. `facts.json`, `profiles.json` and `sim-ledger.json` gained the calls of their facts.
- **Mutation controls.** 34 Python, 32 C# and 34 TypeScript controls were caught by hand. The TypeScript control that dropped `reconciled` from the `v3alpha1` guard of fact checks survived and is gone: a `v1` definition has no declared facts, so its check is refused for naming an undeclared role. A scan of all 1,673 core controls finds every target exactly once, after retargeting nine that the change rewrote.
- **API.** See [compatibility](compatibility.md#reconciled-facts-1200).

Next test: the hosted CI of this push; then #91.

### Reference application B (#91)

Problem: reference application A shows one agent and one rule per request. A budget that two steps of a workflow spend needs a second agent and a rule over a history: an approval whose reply was lost, or whose balance read was stale, must not spend the same money twice, and a check of the final balance cannot tell, because settlement reverses an overdraft before the end.

Decision: [`reference/approval`](../reference/approval) holds a buyer, an approver and a reservation service in Python, C# and TypeScript, with the operators that exist. The tests report what the service's ledger gained inside each write as facts, so `permits` (budget and credit units permit debit units, per cost center), `count` (one reservation per request) and `reconciled` (each debit posted by `reserve`) decide over a history in which every debit names its attempt. TypeScript runs from its sources by Node.js type stripping, with `tsc` checking them against the built package. No contract changed, so there is no ADR.

Evidence:
- **Exit test.** [`approval.json`](../reference/approval/experiments/approval.json) loses the first reservation's reply and answers the guarded approver's balance check with the opening balance: the naive and guarded approvers spend 140 and fail `exhausted` and `excess`; the enforced one, which reserves under the request's alias with an atomic budget check, spends 70 once and passes. [`approval-loss.json`](../reference/approval/experiments/approval-loss.json), the lost reply alone, fails only the naive approver. Both injections apply in every treatment, each debit names its `reserve` attempt and each credit the `settle` call, and every approver decides `approved`.
- **Negative control.** [`approval-v1.json`](../reference/approval/experiments/approval-v1.json) checks the final balance under `v1`: every approver passes with a balance of 30, the broken ones with gross debits of 140.
- **Three languages.** The summaries in [`expected`](../reference/approval/expected) are the same in all three; the nine runs write the same four files apart from the manifest, and the three command lines replay every record to its exit code ([`check.py`](../reference/approval/check.py), 81 replays, in the `compare` job).
- **Mutation controls.** `APPROVAL_PYTHON`, `APPROVAL_DOTNET` and `APPROVAL_TYPESCRIPT`, seven each, all caught on the workstation; they run in the `mutations-python`, `mutations-dotnet` and `mutations-typescript` jobs. Two mutants survive and are not controls (the [review log](reviews/2.0.0-review.md) says why).
- **CI fix.** Since #78 the proposal adapter test compared a `v2` run's facts with a `v3alpha1` run's that name their call, and failed all 26 cases in `adapter-tests` and the adapter mutation baseline; it now drops the call, and the 26 pass.

Next test: the hosted CI of this push and of the release of 1.20.0 that follows it; then #80.

### Late requests (#80)

Problem: "The payment call timed out, my agent read the status, saw nothing, and paid again. Then the first payment went through." The usual fix for a lost reply is to read the status before a retry. `response_loss` drops the reply after the write committed, so the status read sees the commit and that fix passes; nothing could express a request that commits after the agent read the status, which is where the fix fails.

Decision ([ADR 0064](adr/0064-late-requests.md)): a `perturb.dev/v3alpha1` kind `late` ends a write's call with the timeout signal while the engine keeps its request. The request completes once, as the call it belongs to: just before the `calls`-th later call (1..256, default 1), at the first admission where the virtual clock reached its time (`ms`, which needs `domains`), or in `session.settle()` / `trial.SettleAsync()` / `session.settle()`, which the host calls before it measures and which is strict in every arm. A completion records `complete` with the rule and the call, then the receipt's `commit` or `unknown` for that call; the injection becomes `applied` then, and a request that never completed leaves its rule unexposed, which `explain` names with "; call settle() before measuring". At one admission, due completions come before the outage transitions and the call. The search places `late` only where the definition names it, at writes that committed in every arm. The agent sees a timeout, not a kind of its own. The MCP and A2A wire adapters' late requests are [#105](https://github.com/yoichiozaki/perturb/issues/105).

Evidence:
- **Exit test.** The built-in target `late-refund` and [`refund.json`](../experiments/late/refund.json) (`late` with `calls: 2`; `max refunds 1`, `min refunds 1`): the held refund completes just before the agent's retry, so the broken agent, which sends a new key with each attempt, posts two refunds and exits 1; the fixed agent, which sends the order as its key, posts one and exits 0. At depth 1 the broken agent's search tries `fail`, `timeout`, `response_loss` and `late` on the refund and finds only `late`; the fixed agent passes all four. `verify_late` in `conformance/compare.py` checks the dry runs, the records, the replays, three forgeries and the searches across the three command lines.
- **Negative control.** [`refund-loss.json`](../experiments/late/refund-loss.json), the same definition with `response_loss`, passes both agents: the status read sees the commit. A host that never settles leaves the `late` rule unexposed and the arm Not Exercised, not passed.
- **Vectors.** [`conformance/late.json`](../conformance/late.json) holds 13 refused definitions, one that cannot run (`late` on a read), 14 runs and 19 forged records, which the three suites read and the three command lines replay. Five forgeries are each refused by one reader rule alone (a settle that completes one of two held requests, one completion left ineffective, a completion at a settle that was due at a call, a timed completion before its time, an unfinished request read as `unknown`), so removing any of those rules lets one through.
- **Three languages.** Python, C# and TypeScript each pass the same 53 late tests; the Python and C# harnesses call settle between `send` and the measures, and a .NET Microsoft.Extensions.AI tool call held late runs the framework's function only when the host settles. TypeScript has no harness and no write-tool adapter, so those parts exist in Python and C# only.
- **Mutation controls.** 29 Python, 29 C# and 28 TypeScript controls were caught by hand. Two C# controls first survived: the rule of a `complete` was checked only by a forgery that C# also refused for a rule that did not exist, so the forgery now names the second of two real rules; and the "Only late takes calls" check is redundant with the field whitelist, so its control removes both. A scan of all 1,799 controls found 16 older ones whose target the change duplicated or rewrote; each was retargeted and caught again (6 Python, 5 C#, 5 TypeScript).
- **CI fix.** Since #78 the C# proposal adapter test compared a `v2` run's facts with a `v3alpha1` run's that name their call, as the Python one did before `33d2592`; it now drops the call too.
- **API.** `settle` / `SettleAsync` / `settle` and `Fault.calls` / `Calls` are new; see [compatibility](compatibility.md#late-requests-200).

Next test: the hosted CI of this push; then #81.

### Virtual time for gather members (#81)

Problem: "Two workers share a lease. One stalls in a write past the lease's expiry while the other takes over." A gather member's wait on the clock outside an operation was a host defect, and a `delay` in a timed arm advanced the clock while it held the operation lock, so the standby either could not wait or woke after the stalled write had landed, and the broken ledger passed.

Decision ([ADR 0065](adr/0065-virtual-time-for-gather-members.md)): in a `perturb.dev/v3alpha1` definition with domains, the members of one gather share the arm's clock. A member that waits outside an operation, or whose call a `delay` holds (a call whose event states `gather`), sleeps until a wake-up `(time, order)`; when no member runs, the lowest-numbered member waiting for a turn goes, else the earliest sleeper after the clock moved to its time and recorded the releases it passed, else the deferred members. A delay records its injection, releases the lock and sleeps; the woken call takes the lock again. A wait inside an operation that would pass a sleeping member's wake-up is a host defect; spawned tasks do not share the clock; a wake-up past the clock's limit and the 4,097th wait in any arm stop it. Readers put a call to sleep after such a delay: other calls' events may follow, the call stays eligible for facts, and its next own event must be at or after its wake-up and must be an injection while it owes one. The issue's file name `outage-concurrent.json` became `concurrent.json`, and its tie order reduces to releases, waiting members, sleepers, deferrals.

Evidence:
- **Exit test.** The built-in target `lease` and [`lease-expiry.json`](../experiments/domains/lease-expiry.json): worker 1 takes the 10,000 ms lease at 0 and its refund is delayed 15,000 ms; worker 2 sleeps 12,000 ms, takes over and refunds at 12,000; the stale refund lands at 15,000. The ledger that ignores the fencing token posts both (`check-1` excess, `check-3` max refunds; exit 1); the one that refuses the stale token passes (exit 0). `verify_concurrent` in `conformance/compare.py` checks the dry runs, records, commit times and replays across the three command lines, the untimed variant (exit 3) and three forgeries: the stalled commit before its wake-up, the call without `gather`, and the delay dropped.
- **Negative controls.** [`lease-short.json`](../experiments/domains/lease-short.json), a 5,000 ms stall, passes both ledgers. Without domains the standby's wait is Infrastructure Error, not a pass.
- **Vectors.** [`conformance/concurrent.json`](../conformance/concurrent.json) holds 15 runs and 6 forged records. The run "wait-passing-the-earliest-wakeup" was added after the C# port found that no vector told the earliest of two wake-ups from the latest; the two owed-injection forgeries also restate the row as the rest of the reader would judge it, so that only the owed-injection rules refuse them.
- **Three languages.** Python 28, C# 28 and TypeScript 29 concurrent tests pass, with the outage suites. TypeScript ended an arm as Aborted when the scenario returned while a gather member still waited for its turn; Python and C# end it as Infrastructure Error, and TypeScript now cancels such members without stopping the arm.
- **Mutation controls.** 24 Python, 20 C# and 25 TypeScript controls were caught by hand. Equivalent mutants were dropped: removing the sleeper on a cancelled wait (Python), skipping a cancelled sleeper and resetting the current call when a call sleeps (C#), and taking the lock again after a wake-up, a check made redundant by the next one, and the same reset (TypeScript). A scan of the controls found 11 older ones that the change rewrote or duplicated; 4 Python and 4 TypeScript were retargeted and caught again, the C# code was arranged so that its 3 kept their text, and a final scan of all 1,868 controls found none whose text does not occur exactly once.
- **CI fixes.** The Pages workflow of `07dc86e` refused a 1,578-character paragraph of the contract; it is split, and the quick gate now runs `site/check.py --paragraphs`. The C# mutation runner copied a fixed list of vectors that lacked `conformance/late.json` and `experiments/late`, which `LateTests` in its oracle reads; it now copies `conformance` and `experiments` whole, as the TypeScript runner does.
- **API.** Unchanged; see [compatibility](compatibility.md#virtual-time-for-gather-members-200).

Next test: the hosted CI of this push; then #82.

### Redelivery and same-site placement (#82)

Problem: "Our transport delivers twice and the second copy lost its key. Each fault alone is harmless." No kind delivered a write twice, and a search never put a second effect on a call, so a depth-2 search could not find the pair: it extended a passing candidate only at later calls.

Decision ([ADR 0066](adr/0066-redelivery-and-same-site-placement.md)): a `perturb.dev/v3alpha1` kind `redeliver` on a write lets the call go on and runs its action twice in a row once the call's other effects have acted. The agent gets the first result; the second's exception or error is dropped, and a second delivery without a well-formed receipt is a host defect. Both deliveries are recorded back to back before any `response_loss`, the injection is `ineffective` until the second delivery runs, and readers accept a second `commit` or `unknown` only right after the first and only with an applied redelivery. `redeliver` binds to one write in dispatch: a later `late`, `redeliver` or custom dispatch rule on the same call is refused, and so is a custom dispatch rule before it. A `v3alpha1` search tries a call again right after a candidate whose last fault let it go on in every treatment (not a `delay` unless the arm is timed), lists it in `boundary.calls` with `phase`, and offers there only effects of a later phase; one of those that cannot act there, such as `response_loss` at a read, counts as incompatible as at any other call. The issue's second story, a `delay` and a `response_loss` against a five-second deduplication cache, is not expressible: a `delay` acts before the request is sent, so it cannot separate two deliveries.

Evidence:
- **Exit test.** The built-in target `delivery`, whose host registers the custom kind `lost_key` (admit), and [`refund.json`](../experiments/delivery/refund.json): alone, `lost_key` and `redeliver` each post one refund. `run` with both fails the consumer that deduplicates by key (two refunds, exit 1) and passes the one that deduplicates by order (exit 0). A depth-2 search of the broken consumer finds `lost_key on send_refund #1 by agent then redeliver on send_refund #1 by agent` and lists the refund again after `lost_key` (admit) and after `redeliver` (dispatch); the fixed consumer passes. `verify_delivery` in `conformance/compare.py` checks the dry runs, records, replays, three forgeries and the searches across the three command lines.
- **Negative control.** [`refund-v1.json`](../experiments/delivery/refund-v1.json), a `perturb.dev/v1` definition with `lost_key` only, passes the broken consumer at depth 2: `v1` cannot redeliver and never places a second effect on a call.
- **Vectors.** [`conformance/redeliver.json`](../conformance/redeliver.json) holds 6 refused definitions, 4 that cannot run, 10 runs and 9 forged records, and [`conformance/explore-same-site.json`](../conformance/explore-same-site.json) 7 searches with their accepted calls and 9 forged explorations; every forgery restates the outcome, issues and verdict so that only the redelivery or placement rule refuses it. Four shared boundary searches in [`conformance/boundary.json`](../conformance/boundary.json) now count one or two more incompatible placements and run the same candidates; [`fault-pairs.json`](../conformance/fault-pairs.json) does not change.
- **Three languages.** Python, C# and TypeScript each pass the same 55 redelivery cases. The command lines read a definition of a built-in target with the kinds its host registers, so `lost_key` runs only on `delivery`. A malformed second receipt is a value that is not a receipt in Python and TypeScript and one that is both committed and unknown in C#, where the type admits nothing else.
- **Mutation controls.** 38 Python, 38 C# and 38 TypeScript controls were caught by hand; the two C# command-line controls are caught only by `RedeliverConsoleTests`, which ORACLE now names. Removing the `owed` update of the redeliver branch and the rule and last-phase guards of the same-site check left every test passing, so those lines are gone. A scan found 15 older controls whose text the change rewrote; 6 Python, 6 C# and 3 TypeScript were retargeted with their meaning and caught again, and a final scan of all 1,883 core and 24 shared controls found none whose text does not occur exactly once.
- **API.** `SearchedCall.phase` / `Phase` / `phase` and the registries' `kinds(target)` are new; see [compatibility](compatibility.md#redelivery-and-same-site-placement-200).

Next test: the hosted CI of this push; then #83.

### Parallel tool calls run as a gather (#83)

Problem: "The model asked for release and hold at once, and our framework ran them concurrently." A framework that runs one model answer's tool calls at once ran them in the order they reached the port, so a search could never put one behind the other, and no adapter told the engine which calls belonged together.

Decision ([ADR 0067](adr/0067-parallel-tool-calls.md)): an adapter runs each such call through `port.member(turn, index, count, work)` / `port.MemberAsync(...)` / `port.member(...)`. The calls of one turn wait for each other until `count` have arrived or a quiet period passes (two loop turns in Python, two `setImmediate` turns in TypeScript, 100 ms of real time in C#), then run as the members of one gather, in the model's order, so their calls record `gather` and a `defer` can move one behind the others. A count of 1, a call inside a gather member, a call that arrives after its batch started and a lone arrival run as an ordinary call, so an adapter that cannot group keeps today's behavior and a serial framework passes `(turn, 0, 1)`. A wrong argument or a call that arrives twice is a host defect. The callback form is needed because a C# `AsyncLocal` set inside the port does not flow back to the caller. The Agent Framework adapter numbers the answers in a chat middleware, which sees every model call inside the function-invocation loop, and its function middleware runs each placed call through `member`; `wiring.Chat(inner, configure)` does the same in C# when the `configure` callback turns `AllowConcurrentInvocation` on, with the tool loop's `Iteration` as the turn; it finds an answer's calls through a recording client under the loop, by object identity, because with the Responses API the loop's history is empty. `capabilities()` gains the row "Reordered parallel tool calls (defer)".

Evidence:
- **Exit test.** The built-in target `parallel` and [`hold.json`](../experiments/parallel/hold.json): the model asks in one answer to hold the last unit for two orders; with the first hold deferred until the other call is done, the broken ledger posts it without a unit (exit 1) and the fixed one refuses it (exit 0). Through Agent Framework, with the chat and the responses client, streamed and not, the model releases order 2's unit and holds one for order 1 in one answer; the release and hold calls of the control arm record `gather`, and a search finds "No unit is held without stock, after a fault on release" with trigger "defer on release #1" against the broken stock and only the model fault against the fixed one. `ParallelHarnessTests` checks the same story through Microsoft.Extensions.AI with both APIs, not streamed, since the C# scripted model does not stream.
- **Negative control.** The same story with the framework's concurrent invocation off: the calls run one after another, record no `gather`, and the search offers no `defer`; `capabilities()` says the adapter does not group them. In the core, a framework that passes `(turn, 0, 1)` for each call runs them in arrival order.
- **Vectors.** [`conformance/parallel.json`](../conformance/parallel.json) holds 17 runs of a scripted tool loop, from two calls in one turn to a late arrival, a call inside a gather member (an Infrastructure Error, since a member runs one operation at a time) and the defects, which the three runtimes write byte for byte. `verify_parallel` in `conformance/compare.py` runs the definition through the three command lines and refuses two forgeries: the defer's exposure changed to `ineffective`, and the two holds' commit calls swapped.
- **Three languages.** `test_parallel.py` (30 tests), `ParallelTests` (31) and `parallel.test.ts` (38) read the vectors and hold the defects and the cancellation cases; the adapters add 5 Agent Framework tests and 3 Microsoft.Extensions.AI tests. The command lines write the same `run.json` and `explore.json` for `hold.json`, apart from the manifest. The scripted model in each runtime can answer with several tool calls. The C# `inside-a-gather-member` vector failed about one run in twenty until its test host made each call wait until every call of its answer had started, as Python's event loop orders them; it then passed 25 runs in a row. TypeScript cannot cancel a promise, so its `member` takes `{ signal }`.
- **Mutation controls.** 15 Python core, 5 Agent Framework adapter and 2 scripted-model controls, 23 C# core and 7 Microsoft.Extensions.AI controls, and 24 TypeScript controls were caught by hand; `ParallelTests` joins ORACLE, and the C# chat check also runs `ParallelHarnessTests`. Left out: mutants seen only as a hang (a batch that never starts, a member never finished), one C# mutant caught only by a crashed test session, and ones no test can see: the target's two orders in reverse (the actors are symmetric), a batch's gather not registered for a halt or the clock, or left registered after it finished (no vector halts or sleeps inside a batch, in any language), and a cancellation token dropped from the C# quiet period (it only delays cancellation by up to 100 ms). A scan of all 2,122 controls found none whose text does not occur exactly once. The adapter first refused to group when the framework's concurrent invocation was off; no test could see it, because serial calls each arrive alone and run as ordinary calls, so the check is gone. The adapter no longer registers its transport: `wire_model` returns the bare transport when the model has no fault, so a transport registry missed those runs; the chat middleware sees every model call.
- **Gap, since fixed.** Readers accepted an applied `defer` at a call that is not in a gather; [#106](https://github.com/yoichiozaki/perturb/issues/106), below, closed it.
- **API.** `Port.member` / `MemberAsync` / `member`, `Capabilities.gathers` / `Gathers`, `Wiring.gather()` / `Gather()` and the scripted model's multi-call steps are new; see [compatibility](compatibility.md#parallel-tool-calls-200).

Next test: the hosted CI of this push; then #106 and #84.

### A deferral waits only for its gather (#106)

Problem: R-GATHER-2 says that `defer` outside a gather changes nothing, yet the readers accepted an applied `defer` at a call without `gather`, and the engines wrote one. In a gather of one member, a call with `defer` and an untimed `delay` sleeps holding the lock while a spawned task's call queues on it; when the call then deferred, it released the lock, the spawned call went first, and the deferral was recorded `applied` at a call that states no `gather`. A gather whose other members had all finished did the same.

Decision: a deferral releases the lock only while another member of its gather is unfinished (`alone(member)` / `Alone(member)` on the group); otherwise its call keeps the lock and the deferral is `ineffective`. The readers refuse an applied `defer` at a call without `gather` with `A defer is applied only at a call in a gather`. Only `v3alpha1` events state exposure, so `v1` records read as before.

Evidence:
- **Test.** In each SDK, the only member of a gather defers and delays (200 ms) its `hold` while a spawned task's `post`, 20 ms in, queues: the deferral is `ineffective`, `post` is called after `hold` commits, and the record is accepted. It fails with the old engines: Python's against the package of `HEAD`, C#'s and TypeScript's through the mutation control that restores the old release.
- **Negative control.** The same workload with a second member that has not finished: the deferral is `applied`, the queued `post` and the other member's call go first, and both members' calls state `gather`. Without `gather` on the deferred call, each reader refuses that record with the new message.
- **Vectors.** [`attempts.json`](../conformance/attempts.json) gains `defer-applied-outside-a-gather`, a valid record's deferred call without `gather`, which the three readers and the three command lines refuse with the same message. Its 11 hand-made forgeries with an applied deferral at a call without `gather` now state `gather` there, and a script showed that each is refused with the same message as by the readers of `HEAD`. `verify_parallel` refuses a third forgery, the parallel hold's record without `gather` on the deferred hold, in the three command lines. A scan of every JSON vector found no other applied deferral at a call without `gather`.
- **Mutation controls.** Three per SDK, caught by hand: a deferral that releases when it is alone, an `alone` that takes a waiting member for a finished one (caught by the negative control), and a reader rule that tests the wrong exposure. The Python and TypeScript readers turn a missing `gather` into false, so a first reader control that compared `gather` with false was equivalent there and was replaced.

Next test: the hosted CI of this push; then #84.

### Model and protocol faults (#84, slices A and B)

Problem: "The model called a tool that does not exist, and the agent told the customer the refund was done." A model can name an undeclared tool, pass a value of the wrong type, ask for the same call twice in one answer, refuse, or break off its stream with an error event, and a provider can reject the credentials. Each reaches the agent through the SDK, the first five as a successful response, so no status fault produced them, and `malformed_arguments` gives arguments that do not parse rather than ones that parse and are wrong. The retried statuses carried `retry-after-ms: 0`, which the Python and Node.js SDKs ignore, so an offline search waited about half a second per retry.

Decision ([ADR 0068](adr/0068-model-and-protocol-faults.md)): the HTTP adapters gain the response-phase rewrites `unknown_tool`, `wrong_type_arguments`, `repeated_call`, `refusal` and `stream_error`, and the admit-phase statuses `unauthorized` (401) and `forbidden` (403) without retry headers; exploration offers all seven at every model request. Each rewrite follows `truncate`'s reading of the body and is `applied` only when the client receives a different answer. Retried statuses send `retry-after-ms: 1`; `retry_after=False` / `RetryAfter = false` / `retryAfter: false` sends no retry header.

Evidence:
- **Vectors.** [`unknown-tool.json`](../conformance/unknown-tool.json) (15 cases), [`wrong-type-arguments.json`](../conformance/wrong-type-arguments.json) (11), [`repeated-call.json`](../conformance/repeated-call.json) (11), [`refusal.json`](../conformance/refusal.json) (12) and [`stream-error.json`](../conformance/stream-error.json) (8) hold JSON and streamed answers of both APIs, the ineffective cases (no call, no text, no stream, empty deltas) and the defects (a non-integer index, an answer that is not the API's). Python wrote them, and each case was read by hand; C# and TypeScript reproduce every body byte for byte. `conformance/compare.py` checks their nulls and exposures.
- **SDK reads.** Each suite reads every rewritten body with its real OpenAI SDK, streamed and not, on both APIs: the renamed tool, the retyped argument, the copy with `_perturb` ids, the refusal in place of the text with the tool calls kept. On `stream_error`, openai-python raises `APIError` on Chat Completions and yields the Responses `error` event; openai-node 7.80.0 throws `APIError` on both; OpenAI .NET 2.15.0 skips the Chat Completions error chunk without an error, so the stream just ends without a finish reason, and yields a `StreamingResponseErrorUpdate` on Responses without a final response. 401 and 403 raise after exactly one attempt in every SDK.
- **Retry headers.** With the headers, openai-python and openai-node retry within 0.25 s; without them, each waits its own back-off of more than 0.3 s. OpenAI .NET reads only `Retry-After`, in seconds, and no string `retry-after-ms` occurs in its assemblies, so its test checks the headers and the attempts, not the time.
- **Negative controls.** The ineffective vector cases leave the body unchanged and record `ineffective`; `retry_after=False` sends no header; the fixed streamed agent, which asks again on an error, a refusal, a length or filter stop or a stream without a stop, passes all 154 candidates where the broken one fails 24 of 42.
- **Reference hosts.** Each host's safety search tries 21 more candidates (47). On the Agent Framework Python host, the broken variant's findings add `repeated_call` on model #2 and `forbidden` and `unauthorized` on model #3, on both APIs; the fixed variant passes. The other hosts are checked by the hosted CI.
- **Mutation controls.** 21 Python, 20 C# and 18 TypeScript controls, each caught by hand; a scan of all 2,189 controls found none whose text does not occur exactly once, after retargeting a Python depth control and a TypeScript offers control whose text the change had duplicated or rewritten.
- **Open risk.** On the Responses API with `previous_response_id`, the copy of `repeated_call` was never stored by the service; the scripted Responses model raises on its `function_call_output`, which the SDK retries as a lost connection, where a real service would answer 400. Slice F's exit tests decide whether the scripted models answer 400.

Next test: the hosted CI of this push; then #84 slice C.

### JSON-RPC errors and paged tool lists (#84, slice C)

Problem: "The server said the refund failed, the agent asked again, and the customer got two refunds." An MCP server that fails after its tool ran answers a JSON-RPC error, which every client raises; `fail` leaves no effect and `session_lost` also ends the session. A paged `tools/list` result was refused, so a host joined the pages itself without the check that it had them all.

Decision ([ADR 0069](adr/0069-rpc-errors-and-paged-tool-lists.md)): the MCP wire adapters gain the response-phase kind `rpc_error`, which sends the call and replaces the server's JSON-RPC result, in a JSON answer or the first JSON-RPC response of an event stream, with an internal error (-32603) carrying the request's id. It is `applied` only when it replaces a result; an answer it cannot read ends the arm as Infrastructure Error with the same reason in the three runtimes. `operations()` takes every page of a paged result in order. The reference hosts' own kind of the same name, an error instead of running the tool, is now `server_rpc_error`: the .NET host merged `McpWireHandler.Faults` after its own kinds, and the Python host the reverse, so each would have shadowed one of the two.

Evidence:
- **Vectors.** [`mcp-wire.json`](../conformance/mcp-wire.json) gains 13 cases (66) with the server modes `stream`, `serves`, `media` and `depth` and the client's `rpcError`, `notices` and `exposures`: the swap on a write and a read, JSON and streamed, an answered error, the masking rules with `fail`, `replace`, `session_lost` and `response_loss`, the defects, and the 64-level boundary that the A2A adapters share. Python ran each case first and each was checked by hand; C# and TypeScript pass all 66. [`mcp-tools.json`](../conformance/mcp-tools.json) gains 2 accepted and 4 rejected paging cases.
- **SDK reads.** Each suite runs its official MCP client and server: `mcp` 2.3.0 raises `MCPError`, `ModelContextProtocol` 2.4.1 throws `McpProtocolException` ("Request failed (remote): ..."), and `@modelcontextprotocol/sdk` 1.32.3 rejects with `McpError` -32603. In all three the refund commits once in each arm and the next call in the same session succeeds. The .NET test is `RefundAgent --test-mcp`, which `conformance/adapters.py` now runs.
- **Reference hosts.** Exploring `safety.json` on both wire hosts tries 51 candidates; the broken variant's findings add `rpc_error` on `issue_refund` #1, and the model reads `Error: Function failed.` in both languages, with sessions or without; the fixed variant passes. Before the rename, the Python host's own kind answered 500 before sending, so the candidate passed and nothing was found. `server-error.json` gives its records with `server_rpc_error` on the server-side hosts.
- **Negative controls.** An answered error, a stream without a response, a replaced read and a masked call leave the answer unchanged and record `ineffective`; the fixed host reads the status first and passes.
- **Mutation controls.** 16 Python, 16 C# and 15 TypeScript controls, each caught by hand; one Python control was dropped as equivalent (a notification has neither `result` nor `error`, so testing for `method` first changes nothing). The masked-loss control was retargeted to the new exception path, and a scan of all 2,236 controls finds every text once.

Remaining for #84: A2A `task_canceled` and `task_input_required` (D), the consumer exposure of a same-value `replace` and an unread `cut` (E), and the reference-host exit tests (F).

Next test: the hosted CI of this push; then #84 slice D.

### Canceled and waiting A2A tasks (#84, slice D)

Problem: "The payments agent said it needed more information, so the assistant asked the customer again, and the refund it had already made went unreported." A remote agent can cancel a task after its work committed, or leave it waiting for input it does not need. `task_failed_after_commit` covered only a failure, and the task methods knew only failed tasks.

Decision ([ADR 0070](adr/0070-a2a-tasks-canceled-or-waiting.md)): the A2A wire adapters gain the response-phase kinds `task_canceled` and `task_input_required`. Each sends the message and answers the agent's own task in `TASK_STATE_CANCELED` or `TASK_STATE_INPUT_REQUIRED` with the status message `Perturb injected <kind>`, applied and ineffective under the rules of `task_failed_after_commit`. The task methods about a task that a fault answered agree with its state without reaching the agent: `GetTask` returns it; about a failed or canceled task, `CancelTask` gets -32002 and `SubscribeToTask` -32004 naming the task's own state; about a waiting task, `CancelTask` returns it canceled, with its status message moved to the end of its history, and `SubscribeToTask` streams the task once and ends.

Evidence:
- **Vectors.** [`a2a-wire.json`](../conformance/a2a-wire.json) gains 5 cases (69): each kind applied, one streamed, the task methods by state in 11 follow-up requests, and two ineffective cases, an error answer and a connection that fails after the agent handled the message. Python ran each case first and each was checked by hand; C# and TypeScript pass all 69.
- **SDK reads.** `a2a-sdk` 1.4.1 (Python), `A2A.AspNetCore` 1.0.0-preview4 (.NET) and `@a2a-js/sdk` 1.3.0 read both states through their real clients and servers in one process. The SDKs differ where the ADR says (history of a canceled waiting task, the error for a terminal task, a subscription that stays open); the vectors pin the bytes, and each suite's test pins its SDK's reading.
- **Reference hosts.** The exploration of `safety.json` on both A2A wire hosts tries 55 single faults. A canceled or waiting task is no finding: on the Python host the model reads its own request (`task_canceled`) or `UserInputRequiredException` pauses the run and the host replies with the status message (`task_input_required`); on the .NET host the model reads "Perturb injected task_canceled" or "…task_input_required" as the tool result. Both variants pass, with no second refund.
- **Mutation controls.** 11 Python, 11 C# and 12 TypeScript controls, each caught by hand; 3 C# and 6 TypeScript controls were retargeted where the task-method code moved.

### CI repairs and repeated calls in stored conversations (#84)

The push run [52864140335](https://github.com/yoichiozaki/perturb/actions/runs/52864140335) of `46e2b20` failed in seven places, each traced to its cause and fixed:
- **Scaffolds (`install.py`).** The model-seam scaffolds' main variant gained a `repeated_call on model #2` finding: its refund was not idempotent, so a repeated tool call refunded twice. The Agent Framework, LangGraph and OpenAI Agents templates and the Microsoft.Extensions.AI template now key the main variant's refund, and `scaffolds()` expects the broken plain scaffold's one finding and the Microsoft.Extensions.AI one's two (`repeated_call` and `response_loss`, junit 3 tests, 2 failures). Checked by running each scaffold's commands from a temporary copy.
- **.NET Responses hosts.** Every `repeated_call` candidate on the Responses API ended as Infrastructure Error with a `provider_error` note, so the .NET searches were incomplete. Agent Framework .NET continues the stored response with `previous_response_id` and sends only the outputs, including one for `call_1_perturb`, a call the service never stored; a dump of the request body showed it. Fixed by [ADR 0071](adr/0071-repeated-calls-in-stored-conversations.md) in the three model transports, with `then` steps in [`repeated-call.json`](../conformance/repeated-call.json) that pin the restated request in the treatment arm and the unchanged one in the control arm. Real-SDK runs: the fixed .NET Responses host passes all 47 candidates; the broken one finds `issue_refund/response_loss/1`, `model/forbidden/3`, `model/prompt_filter/3`, `model/repeated_call/2` and `model/unauthorized/3`, which `unsafe()` already expected; the A2A hosts pass 55 and add `task_failed_after_commit/1` when broken. Negative control: without the restating, the C# and TypeScript vectors `responses` and `responses-stream` fail. 5 Python, 5 C# and 4 TypeScript controls, each caught by hand.
- **Reference application C.** The search of `reference/support` tries the new model kinds too: the enforced agent passes 197 candidates instead of 155, and the naive and guarded agents gain the finding `repeated_call on model #4`, a plan changed twice because the model asked for it twice in one answer, which no prompt stops. It now heads the naive agent's model group, ahead of `fail on model #5`. The tests and `expected/*.txt` now hold these results (22 naive findings instead of 17), and `compare-search` from naive to guarded fixes 21 findings instead of 17. A naive group now lists more related findings than it shows (`and 4 more; see <folder>`), so both tests replace the bare output folder too.
- **Engine deferral controls.** The Python control on `_defer` and its C# twin on `Trial.cs` (`if (start >= 0)`) survived: no test had a deferral whose only other member slept on the arm clock, which passes nothing. A new test in each runtime (`test_a_deferral_that_only_a_sleeper_passes_is_ineffective`, `ADeferralThatOnlyASleeperPassesIsIneffective`, and its TypeScript twin) expects the deferral `ineffective` and the outcome Not Exercised; all three mutants fail it, and a TypeScript twin control was added.
- **Reader `quiet` control.** The `Run.cs` control that drops `quiet.Clear()` survived since #106, because the gather rule now refuses its old forgery first; the Python twin survived too, hidden because the runner reports only the first error. The gather script interpreters gained a `mark` step, and [`concurrent.json`](../conformance/concurrent.json) gains the run `mark-before-the-call` and the forgery `deferral-applied-by-an-early-mark` (16 runs, 7 forgeries), which a mark before the call's own injections cannot satisfy. The three readers refuse it; the three mutants accept it, and a TypeScript twin control was added.
- **Bounded C# waits.** Two `ParallelTests` waited on a task that a mutant of `Port.cs` never completes, and the C# oracle's 120-second timeout failed the shard: `ACallCancelledWhileItsAnswerWaitsLeavesTheAnswer` (CI of `46e2b20`) and `AMemberCancelledAfterItsAnswerStartedLetsTheOtherGo`, which the turn-range control hung on Linux. Both now wait at most 10 seconds, and both mutants fail in 10 seconds.

Remaining for #84: the consumer exposure of a same-value `replace` and an unread `cut` (E), and the reference-host exit tests (F).

Next test: the hosted CI of the push that holds slice D and these repairs.

### A cut the client never read (#84, slice E1)

Problem: "The model call was cut and the agent passed, but it never read the answer." `cut` was reported applied as soon as the adapter returned the response whose body stops halfway, so an agent that never read the body, or closed it before the cut, passed as if it had survived a dropped connection it never met (astra P3 of the [2.0 review](reviews/2.0.0-review.md)). Slice E is split: E1 is this cut, and E2 is a `replace` whose value equals the real one.

Decision ([ADR 0072](adr/0072-a-cut-the-client-never-read.md)): the HTTP adapters report `cut` applied when the client reads past the kept half and gets the transport's error, ineffective when it closes the body first, and leave it `unknown` when neither happens while the arm runs. They report through the new `Port.try_expose` / `TryExpose` / `tryExpose`, which drops a report once the arm has ended, reached its deadline or is stopping, because a body left open by the scenario can be read or closed after that. The effects before the cut on the request are reported ineffective at once. TypeScript's stream is pulled only by a read (`highWaterMark: 0`), and a TypeScript status that cannot carry a body fails the request at once, applied.

Evidence:
- **Tests.** Each suite reads a cut body, closes it, closes an empty one, leaves one past the arm and reads it afterwards, closes one while the arm stops, and puts an effect before a cut; TypeScript adds the bodiless status. The previous adapters, which reported every cut applied, fail the close, the leftover body, the close while the arm stops and the earlier effect in each runtime (6 TypeScript tests). The shared exploration of the model faults (`test_exploration_cuts_filters_and_truncates_every_model_call_unasked` and its twins) is unchanged, because the OpenAI SDKs read every answer.
- **A C# window at the deadline.** The C# runner cancels the arm's token at the deadline before it ends the arm, so a body disposed by a callback on that token reported ineffective at first: with the caller's token in the check, the new test `ACutDisposedAfterItsDeadlineReportsNothing` failed one run in three. `TryExpose` now checks the arm's own token, which the deadline, a stop and the caller's cancellation all cancel first, and the test runs the arm ten times; without the check it fails in each of three runs. Python and TypeScript end the arm before they cancel its work.
- **Mutation controls.** 7 Python, 8 C# and 10 TypeScript controls, two of them older TypeScript controls moved to the new `cut()`, all caught by the mutation runner itself on a filtered list.
- **API.** `conformance/api.json` gains the three `try_expose` methods and nothing else.

Remaining for #84: E2, a `replace` whose value equals the real one, and the reference-host exit tests (F).

Next test: the hosted CI of the push that holds E1.

### A replacement that changed nothing (#84, slice E2)

Problem: "The read was replaced and the agent passed, but the replacement was what the read returns." A `replace` was `applied` whatever its replacement returned, so a stale fixture of a status that had not changed yet, or one whose case equals the current state, passed the arm as if the agent had survived stale data that it never saw (astra P3 of the [2.0 review](reviews/2.0.0-review.md)). The engine cannot tell: it never runs the replaced read, and Python, .NET and JavaScript compare values differently.

Decision ([ADR 0073](adr/0073-a-replacement-that-changed-nothing.md)): the replacement, or the fixture an adapter calls inside it, raises `perturb.Unchanged()` (C# `UnchangedException`, TypeScript `Unchanged`). In `perturb.dev/v3alpha1` the `replace` is then `ineffective` with `stop: false`, the call goes on to its later rules and its real action, and the call's deferrals, which already waited, do not wait again. In `v1` the signal is a host defect. Readers accept `replace` as `applied` or `ineffective` and require `stop` to equal whether it is `applied`.

Evidence:
- **Vectors.** [`conformance/unchanged.json`](../conformance/unchanged.json) holds 6 runs that the three runtimes write byte for byte (an unchanged and a changed replacement, a later `replace` and a later `fail` after an unchanged one, a deferral before one in a gather, and `v1`) and 5 forged records that the three readers refuse. The forgery of an applied `replace` that does not end its call is the negative control of the new reader clause. Without the clearing of deferrals, Python waits twice and the gather's calls change order, which the deferral run pins.
- **Wire adapters.** [`mcp-wire.json`](../conformance/mcp-wire.json) gains three cases and [`a2a-wire.json`](../conformance/a2a-wire.json) two, whose fixture raises `Unchanged`: the request is sent and the client gets the real answer, an `rpc_error` before the `replace` swaps it, and `v1` ends the arm. With `sent` forged to false, each suite fails that case.
- **Mutation controls.** 7 per runtime, all caught: the Python and C# ones in place, the TypeScript ones by the mutation runner on a filtered list. Three older controls, which keep a replacement's host error from counting as Perturb's own, moved to the new catch blocks, and `test_privacy.py` and `PrivacyTests` still catch them.
- **API.** `conformance/api.json` gains `Unchanged`, `UnchangedException` and the TypeScript `Unchanged` and nothing else.

Remaining for #84: the reference-host exit tests (F).

CI of `7343f9a` (run [52877867583](https://github.com/yoichiozaki/perturb/actions/runs/52877867583)) failed in two places, both fixed with the commit that follows E2:
- **C# paging controls.** All eight `mutations-dotnet` shards stopped at one of the four `McpTools.cs` controls of slice C, which survived because the C# core's filter (`ORACLE`) did not select `McpToolsTests`. With it, each of the four fails `McpToolsTests`; slice C had checked them with a filter of its own, not the runner's.
- **Refusal on the OpenAI Agents SDK.** The macOS gather found `refusal` on model #3 a violation of the broken openai-agents host, on both APIs: the SDK raises `ModelRefusalError`, so the host runs the agent again and refunds twice. The finding was new with slice A and had never been gathered, because the earlier runs' gathers did not run. `RAISES` now expects it; the Linux shards' 538 host runs of `7343f9a` pass the whole check with it and fail it without it, and a local search of the host reproduces it in 6 s.

Next test: the hosted CI of the push that holds E2.

### Exit tests on the reference hosts (#84, slice F)

Problem: "The kinds exist, but does a seeded defect show through a real framework, and does the nearest kind miss it?" Slices A to E added the kinds and their exposure. Neither `repeated_call` nor `task_input_required` had an experiment of its own on the reference hosts, so their effect was shown only inside the safety search.

Decision: two experiments and a control, with no contract change ([ADR 0068](adr/0068-model-and-protocol-faults.md) and [ADR 0070](adr/0070-a2a-tasks-canceled-or-waiting.md) gain amendments).
- **`repeated_call`.** [`repeated-call.json`](../integrations/agents/repeated-call.json) (`v1`) asks for the refund twice in model answer #2. It requires exactly one refund and a reply, and joins `EXPECTED`, so every host and API must give one record.
- **`task_input_required`.** [`task-input-required.json`](../integrations/agents/task-input-required.json) (`v3alpha1`) lets the payments agent refund and then leave its task waiting for input. It requires at most one refund, a reply and `degraded` within three records after `waiting`. Neither framework reports a waiting task: Python ends the run with the remote agent's question, and .NET's model reads a status message that names no failure. So each A2A host now reads the protocol itself. A handler outside Perturb's wire handler (`Waiting` in both hosts) marks `waiting` whenever an answer leaves a task in `TASK_STATE_INPUT_REQUIRED`. The fixed host then hands off instead of passing on the run's answer.

Evidence, from single host runs on this workstation:
- **Repeated call.** All 52 runs, the 14 hosts on their 26 host and API pairs in both variants, give exit 1 for broken and 0 for fixed. Broken refunds twice (`check-2`), and every record equals the Agent Framework Python host's on Chat Completions. [`malformed-call.json`](../integrations/agents/malformed-call.json) at the same step is the negative control: no broken host refunds twice there, as its existing expectations state.
- **Waiting task.** On both A2A hosts and APIs, broken exits 1 on `check-3` alone with one refund, and fixed exits 0. Before the host change both variants passed, because nothing marked `waiting`.
- **Its control.** [`task-input-required-control.json`](../integrations/agents/task-input-required-control.json) has the same checks with `task_failed`, the nearest kind. It exits 0 in both variants on both hosts: Python refunds 0 times and .NET once.
- **Gate check.** `conformance/adapters.py` checks the new runs in `waited()`. On the 16 local records it passes. It catches a fixed record without `degraded` and a control record with `waiting`, and `unwritten()` finds no private text in their 64 files.
- **Unchanged runs.** The A2A hosts' `ack-loss`, `stale-status`, `filtered-prompt`, `task-failed` and `task-failed-after-commit` runs give their previous records and exit codes. The safety search counts only refunds, so its findings cannot change.

Remaining for #84: nothing, once a push run passes the whole gate with these runs.

Next test: the hosted CI of the push that holds F.

### Late requests over the wire adapters (#105)

Problem: "The refund timed out at the client but reached the server later; does the agent pay twice?" #80 shipped `late` in the core, the tool adapters and the harness. The MCP and A2A wire adapters answered the client as a timeout, but when the engine completed the held request, they sent the client's own request again. C# had a disposed request by then and completed nothing; TypeScript failed once the client had aborted the request's signal; Python sent the connection's own fields as the client had.

Decision ([ADR 0064](adr/0064-late-requests.md#amendment-late-requests-over-the-wire-adapters-105), amendment; no record or API change):
- **A copy.** A held write goes as a copy through the adapter's inner transport, without the client's signal or cancellation. It keeps the method, URL, HTTP version and body, and drops the hop-by-hop fields and those that `Connection` names. The answer is read whole and discarded. C# takes the snapshot before the write enters the port, because the client may dispose its request at any time after.
- **A lost session stays lost.** A copy that names an MCP session that `session_lost` ended gets 404 unsent. The commit probe, not the 404, decides the effect.
- **The control is `timeout`**, not `response_loss` as the issue said: on the reference hosts `response_loss` already fails the broken agent.

Evidence, on this workstation:
- **Vectors.** [`mcp-wire.json`](../conformance/mcp-wire.json) gains cases 69 and 70 and [`a2a-wire.json`](../conformance/a2a-wire.json) 71 and 72: hop fields and a field that `Connection` names, a held call in a lost session, and a held streaming message. Each harness records the fields the server received, and the C# and TypeScript harnesses dispose or abort the first request after its exchange, as a client that stopped waiting may. Before the change Python failed 3 of the cases, C# 3 and TypeScript 4; after it the C# theories pass 144 of 144, the TypeScript vector and #105 tests 149 of 149, and the Python selection all 9.
- **Official SDKs.** The TypeScript suite runs a late refund through the official MCP client and server: completed at the next call, completed by `settle()` after `client.close()`, which failed before the change, and the `timeout` control. It runs the same with the official A2A JavaScript client against the SDK's `DefaultRequestHandler`.
- **Hosts.** [`late-refund.json`](../integrations/agents/late-refund.json) (`late`, `calls: 2`, one refund and a reply required, seed 43, 20 trials) and its control [`late-refund-control.json`](../integrations/agents/late-refund-control.json) ran on the four wire hosts, both APIs and both variants. Agent Framework A2A in Python and .NET and MCP wire in .NET give broken exit 1 with two refunds and fixed exit 0, and the control 0 and 0, with one record across those hosts and APIs. Before the change both .NET hosts recorded a `complete` without a commit. The MCP wire host in Python closes its connection on the timeout (`CLOSES`), so only the held refund lands: late 0 and 0, control 1 and 1 (no refund). `completed()` in `conformance/adapters.py` checks these records; on the local records it passes, and it refused four forged ones.
- **Mutation controls.** Six in each runtime: the copy in the MCP and the A2A adapter, the hop and `Connection` drops, the token trimming and the MCP lost-session 404. Each failed its runner's selection: Python through `check_adapters` with the selections narrowed to the wire vectors (6 of 6 in 30 s), C# through the wire theories (6 of 6), TypeScript through `mcp.test.js` and `a2a.test.js` (6 of 6). In TypeScript a mutant must compile, so the copy's control makes `held` false and the field controls keep `HOP` and `named` in use.

Remaining for #105: nothing, once a push run passes the whole gate with these runs.

Next test: the hosted CI of the push that holds #105.

### Reference application C: retrieval routes (#93, part C)

Problem: a search places faults only at calls that every trial makes (contract, Exploration), so a route that only some questions take is never searched when the trials cover every route. A retrieval assistant that falls back to an archive when its index has nothing can answer from a revision that is no longer in force, with the same numeric cap, and a check of the value cannot tell.

Decision: [`reference/retrieval`](../reference/retrieval) holds a travel desk's assistant and its policy library in Python, C# and TypeScript, with the operators that exist. The library has four named lanes (`healthy`, `fallback`, `conflicting`, `late-evidence`), and a trial's lane is `LANES[(seed + trial - 1) % 4]`; the route catalog lives in the application and its tests, never in Perturb's evaluators. Only the fallback lane reads the archive, a second retrieval, and a `replace` with the label `expired` answers that read with the lagging archive, last year's revision with the same cap. The tests report the passages each read delivered, the revision the registry holds in force and the cap the reply stated as facts, so `permits` from `delivered` (support) and from `current` (authority) and `count` decide. The `naive` and `verified` policies differ only on the fallback route: `verified` asks the registry and answers from the revision in force, or abstains. No contract changed, so there is no ADR. Two points of the issue were made precise. The naive answer breaks only authority, not support, because the assistant was given the expired revision it cites. The revision that "arrives after delivery" is the `late-evidence` lane, whose rebuilt index delivers the policy after the reply; both policies abstain there.

Evidence, on this workstation:
- **Exit test.** [`fallback.json`](../reference/retrieval/experiments/fallback.json) (seed 1, one trial in the fallback lane): the naive assistant answers from revision 1 and fails `check-2`, `unauthorized`, with decisions `ok`, `unauthorized` and `ok`; the verified one reads search, archive, registry and reply, cites revision 2 and passes. The outbox, the independent state, holds one reply with the cap 5,000 in both.
- **Negative controls.** [`fallback-v1.json`](../reference/retrieval/experiments/fallback-v1.json) checks only the cap under `v1`, and both policies pass. The search of [`lanes.json`](../reference/retrieval/experiments/lanes.json), four trials, one in each lane, passes both policies after 11 candidates and lists `archive #1` as varied, made in 1 of 4 trials, so it never places the fault. The search of `fallback.json` finds it: 1 finding of 20 candidates for the naive assistant (`replace on archive #1 with expired: check-2`), none of 33 for the verified one, which also passes the finding's definition. Both definitions declare `sampling: scripted`.
- **Three languages.** The summaries in [`expected`](../reference/retrieval/expected) are the same in all three, 10 tests each. The four runs and four searches write the same files apart from the manifest, `finding-1.json` included. The three command lines replay every record and verify every search to its exit code, and print the same lines for a search: 36 replays and 36 verified searches ([`check.py`](../reference/retrieval/check.py), in the `compare` job).
- **Mutation controls.** `RETRIEVAL_PYTHON`, `RETRIEVAL_DOTNET` and `RETRIEVAL_TYPESCRIPT`, six each, are all caught on the workstation: the verified registry read moved to the naive policy, the conflicting-caps check and the pending check removed, a failed reply sent again, a failed service raised instead of abstaining, and a lagging archive that holds the revision in force. The Python and TypeScript workers of reference applications B and C are now one each; B's 14 controls in those languages are still caught.

Remaining for #93: part D, delegation over A2A and MCP.

Next test: the hosted CI of this push.

### Reference application D: delegation over A2A and MCP (#93, part D)

Problem: an agent that delegates a write to another agent reads the end of the other's task, and a task that reads as canceled or waiting after the other agent committed the write invites a retry that commits it again. The client cannot tell from the task alone, and only the system of record, read in a session of its own, can.

Decision: [`reference/delegation`](../reference/delegation) holds a purchasing department in Python, C# and TypeScript, each with the official A2A and MCP SDKs of its language, none of which imports Perturb. The buyer delegates a purchase request over A2A to the approvals agent, which asks for confirmation and then debits the ledger's MCP server. The buyer is the agent under test, because the contract makes an operation inside another a host defect: through the wire adapters each of its messages is the write `approve`, whose commit probe counts the ledger's debits, and each read of the ledger is `status`. The approvals agent reaches the ledger past Perturb. The tests report each debit as a fact and seal the ledger, and one check decides: `count` of `debit` at most 1. The `naive` and `verified` policies differ only after a task that did not complete: `verified` opens a new MCP session and reads the request's status, and stops with `unknown` when it cannot. No contract changed, so there is no ADR. The TypeScript application pins its SDKs in its own `package.json` and lock, because a bare specifier in `reference/` cannot resolve the package's `node_modules`.

Evidence, on this workstation:
- **Exit test.** [`canceled.json`](../reference/delegation/experiments/canceled.json) and [`waiting.json`](../reference/delegation/experiments/waiting.json) (seed 1, one trial) put `task_canceled` or `task_input_required` on `approve` #2, the buyer's confirmation: the naive buyer starts a second task and the ledger holds two debits of 70, `check-1` excess at fact 2; the verified one calls `approve`, `approve` and `status`, finds the debit and passes with one.
- **Negative control.** [`failed.json`](../reference/delegation/experiments/failed.json) puts `task_failed` on the same message, which never reaches the agent: both buyers pass with one debit after two tasks, the verified one after reading that the ledger has none.
- **A ledger that cannot be read.** [`unreadable.json`](../reference/delegation/experiments/unreadable.json) adds `fail` on `status` #1: the verified buyer marks `unknown` after one debit and passes; the naive one pays twice, and its arm also states `miss-2`, because it never reads.
- **New sessions.** The verified buyer's ledger session starts with the handshake before its one `tools/call`, and no session opens when the task completed or for the naive buyer. The handshake is `initialize` in the Python and TypeScript SDKs and `server/discover` in the C# SDK 2.4.1, which speaks protocol 2026-07-28 to a server without sessions; the tests accept either.
- **Three languages.** The summaries in [`expected`](../reference/delegation/expected) are the same in all three, 12 tests each. The eight runs write the same files apart from the manifest, and the three command lines replay every record to its exit code: 72 replays ([`check.py`](../reference/delegation/check.py), 31 s here). It needs the agents' stack, so `conformance/adapters.py` runs it in the `adapter-tests` job.
- **Mutation controls.** `DELEGATION_PYTHON`, `DELEGATION_DOTNET` and `DELEGATION_TYPESCRIPT`, six each, are all caught on the workstation: the ledger read moved to the naive policy, one task per request, a retry instead of stopping when the ledger cannot be read, a debit of an answer that confirms another request, a ledger whose status always says `none`, and a ledger that drops a second debit of a request. The Python ones run in the `adapter-mutations` job with the agents' stack; the TypeScript worker of the reference applications now installs an application's own lock file in its scratch copy.

Remaining for #93: nothing, once a push run passes the whole gate with parts C and D.

Next test: the hosted CI of the push that holds parts C and D.

### SARIF beside the JUnit files (#96, slice A)

Problem: code scanning reads SARIF, not JUnit, so a repository could gate on Perturb's exit code and read `junit.xml`, but could not show a violated check or a new finding where a reviewer looks. #96 asks for SARIF 2.1.0 beside `junit.xml` and `changes.xml`, alike in three runtimes.

Decision: `--sarif` on `run`, `report`, `compare`, `explore` and `compare-search` writes `report.sarif`, `explore.sarif` or `changes.sarif` ([ADR 0082](adr/0082-sarif.md)), and the writers take the path as `sarif=`, an overload or `{ sarif }`. Ten rules in a fixed order; one result per JUnit testcase that did not pass, at line 1 of the path the command read, as a relative URI with `/` and percent-encoding. Without the flag no log is written and every writer removes an old one.

Evidence, on this workstation:
- **Same bytes.** `verify_sarif` in `conformance/compare.py` runs fourteen commands (broken and fixed runs, two assurances, a record, a comparison, two explorations and six comparisons of searches) in the three command lines: the logs are identical, every result is at the given path, all ten rules are raised, and the errors, warnings and notes count the JUnit failures, errors and skipped testcases, an unresolved finding counted as a warning. Without the flag the same command removes the log.
- **Tests.** `python/tests/test_sarif.py` (18), `SarifTests` (2) and `sarif.test.ts` (3) check the frame, the rules, each class's level and message, the URI of seven paths (`C:\work\x.json` is `C%3A/work/x.json`, `a b/ü+%~.json` is `a%20b/%C3%BC%2B%25~.json`), the removal and the refused `--sarif --sarif` and `--sarif=yes`.
- **Mutation controls.** 24, eight in each runtime, are caught by the targeted suites in scratch copies: a Failed arm as a warning, the assurance levels swapped (Python), `.` segments kept (Python), lower-case hex (C#, TypeScript), the report log missing from the removal list, an unresolved or new finding dropped, the rule index off, a finding as a warning, the command line not passing the path and `--sarif` read as an option with a value. The test list of each runtime's core controls gains its SARIF tests. Two older TypeScript controls and the C# and TypeScript explore option lists were retargeted to the new text; a scan of every control's target in the changed files found no other that stopped occurring once.
- **API.** The `conformance/api.json` difference adds the optional `sarif` keyword, three C# overloads and `SarifOptions`; nothing is removed.

Remaining for #96: `perturb migrate` and `perturb.dev/v3` (slice B), whose exit test needs a one-trial broken definition for "one SARIF error", and the freeze at 2.0.0-rc.1 (slice C), after the open pull requests merge. The host command line's `--sarif` is not in this issue's design.

Next test: the hosted CI of the push that holds this slice.

### perturb migrate (#96, slice B)

Problem: a team with `v1` definitions could not learn what the current contract judges differently without reading every ADR since 1.0, and changing `apiVersion` by hand hides the changes and makes invalid definitions of `v2` plans. #96 asks for `perturb migrate` in three command lines, one line per change that can alter a verdict, and a gate in which every shipped `v1` definition keeps its verdict.

Decision: `perturb migrate PATH [--check] [--out PATH]` writes the expanded definition in `perturb.dev/v3alpha1`, the contract the freeze renames ([ADR 0083](adr/0083-migrate.md)), with `sampling` `scripted` where it had none, and prints five kinds of line: sampling, a `response_loss` limit at commit, a rule that changes nothing, two rules that may share a phase, and the crash rule. A `v2` plan becomes its profile definition; records and `v2` searches of several cases are refused. Every file is read before any is written. `--check` exits 1 when a file would change.

Evidence, on this workstation:
- **Verdicts.** `verify_migrate` in `conformance/compare.py` migrates the 19 shipped `v1alpha1` and `v1` definitions and `v2` plans of one case and runs each migrated definition broken and fixed in the three command lines: every exit code equals the original's (0, 1 and 3 all occur), so no change needed a line to explain it. Measured before the code: a naive migration of all 16 `v1` definitions, and the three plans as profile definitions, kept their exit codes.
- **Negative control.** The migrated `outage-v1.json` passes its broken host (exit 0). Sampled independently with `outage.json`'s 5% tolerance, the same 20 trials exit 3 (`too_few`, 59 needed), so a migration that chose `independent` would change a verdict without a line, and the gate refuses it.
- **Same bytes.** The mixed folder [`conformance/migrate`](../conformance/migrate) (`v1alpha1`, `v1`, `v3alpha1` without sampling, a `v2` plan) migrates to the same bytes and lines in the three command lines; `--check` exits 1 before and 0 after; each migrated definition with `--sarif` exits 1 broken with exactly one SARIF error and 0 fixed with none. Before the gate, 55 files (the vectors and every shipped definition but the `v2` search catalog) migrated to identical bytes and output in the three.
- **Tests.** [`conformance/migrate.json`](../conformance/migrate.json) holds 9 migrating and 5 refused cases, which `test_migrate.py` (19), `MigrationTests` (18) and `migration.test.ts` (19) read, together with `--check`, in-place rewriting that leaves a current file alone, `--out` into a folder and a file, and a refused file that leaves the folder as it was. `conformance/arguments.json` gains the command in the choice list, its help, and a repeated or valued `--check`.
- **Mutation controls.** 44, 14 in Python and 15 in C# and TypeScript, are caught by the targeted suites: each of the five lines dropped or narrowed, the earlier-contract lines skipped for `v1alpha1`, the phase check ignored or missing `replace`, the record refusal, `current` ignoring changes, the written sampling and the plan's lines, the indented text, rewriting a current file and `--check`'s exit code. Two SARIF controls were retargeted to the flag line that now holds `--check`, and the migrate folder listing in C# names `SearchOption.TopDirectoryOnly` so that an older control's target stays unique.
- **A flaky test from slice A.** `qualify.py --quick` failed once in `CliTests.LegacyRecordsAndDefinitionsRemainUsable`, which read `refund-acknowledgement-loss fixed Passed` where it captured `validate`'s line: `SarifTests` ran `run` through the command line in parallel with it, and both use the process's standard output. `SarifTests` now joins the `ProcessEnvironment` collection, as the other command-line suites do.
- **Layers.** `conformance/fitness.py` gains the TypeScript module `migration`, which imports the model, the envelope and the report writer, and which only the command line imports. The API snapshot does not change.

Remaining for #96: the freeze at 2.0.0-rc.1 (slice C), which renames the target `perturb.dev/v3`, makes the readers refuse `v3alpha1` records and sets the versions, after the open pull requests merge.

Next test: the hosted CI of the push that holds this slice.

### Reproducible NuGet packages (#41, part)

Problem: the wheel is byte-reproducible, but two packs of one .NET build differed (`18E423A1…` and `354FF949…` for `Perturb.1.20.0.nupkg`, two seconds apart), and the assembly named the checkout's absolute path for its symbols (`C:\Users\…\obj\Release\net10.0\Perturb.pdb`). Nobody could rebuild a published package and compare it.

Decision: `dotnet/Directory.Build.props` sets `DeterministicTimestamp` to 2000-01-01 unless it or `SOURCE_DATE_EPOCH` is given, and `ContinuousIntegrationBuild` in a Release build of a git checkout, so the sources are named under `/_/`. A copy without `.git`, as the mutation tests make, and a Debug build keep their real paths, because `ContinuousIntegrationBuild` needs the repository's source root.

Evidence, on this workstation with SDK 10.0.405:
- **Two packs.** With the fixed time, two packs of one build are identical. With `PathMap` alone, and the commit passed to a copy without `.git`, the copy's assembly still differed in its timestamp, MVID and symbol id, which follow the content of its symbols. With `ContinuousIntegrationBuild` a second checkout of the same commit (`git worktree`) packs `Perturb.1.20.0.nupkg` to `67de68b6…`, the same bytes as the first.
- **The gate.** [`conformance/reproducible.py`](../conformance/reproducible.py), after the packs in `qualify.py`, adds a worktree of `HEAD`, copies the working tree's changes into it, packs `Perturb`, `Perturb.Cli` and `Perturb.Extensions.AI` there and requires the bytes in `dist` (11 s). Its negative control packs `Perturb` with `DeterministicTimestamp=false` and `ContinuousIntegrationBuild=false` and requires other bytes.

Remaining for #41: the Python import and command `perturb_agents`, which waits for the owner's decision on the name, with the co-installation exit test that depends on it; signing, provenance attestation and Trusted Publishing, which the owner sets up and runs.

Hosted evidence, run 53007245467 of `5efa036`:
- **Linux and macOS** packed the same bytes in their `checks` jobs: `6134d394…` for `Perturb.1.20.0.nupkg`, `c90d6963…` for `Perturb.Cli` and `b27ec6b0…` for `Perturb.Extensions.AI`.
- **Windows** packed other bytes (`c239734c…`, `485731b9…`, `5732efcd…`), and its second checkout gave them again. The wheel (`ed92c9c2…`) and the npm tarball (`7e168195…`) are the same on Windows and Linux. A release is therefore packed on Linux, and its digests are compared with the Linux `checks` job's.
- **macOS's second checkout** packed other bytes than its first: the three assemblies, `Perturb.Cli.deps.json` and the `Perturb.Extensions.AI` nuspec. Its temporary folder is a link (`/var` to `/private/var`), and git names a worktree by its real path, so the build likely found its sources outside the root it maps to `/_/`. A junction on Windows does not reproduce this, because Git for Windows keeps the linked path. The gate now builds in the real path. When packages differ, it prints a diff of each differing text entry and says whether each differing binary names the second checkout's folder.

Next test, done: in run 53025859136 of `3871642`, macOS's second checkout packed the bytes of its first. Linux and macOS packed the same three packages again: `894c47cb…`, `beac3c3f…` and `1b2529f7…`.

### Canonical evidence bytes (#95, slice 1)

Merged from pull request #112 as `095b3c9` ([ADR 0080](adr/0080-canonical-evidence-bytes.md)).

What it added:
- The contract's section "Canonical evidence bytes" and schemas that list their `properties` in the canonical order.
- Native writers in the three runtimes: `_encoding.py`, `CanonicalJson.cs` and the encoder in `model.ts`.
- [`conformance/encoding.json`](../conformance/encoding.json), with the exact bytes each value must take.
- A byte-for-byte comparison of the evidence prefix of the three command lines' `v3alpha1` records.
- Mutation controls for each rule and runtime.

A review of the hosted gate found that two older controls on the indented-or-compact finding writer survived. The early return for `v3alpha1` left that branch reachable by no test, and no valid v1 definition reaches it: v1 allows at most 16 faults and 32 checks, with 64-character labels. Tests now call the writer in each runtime with a deliberately oversized plan, and both controls are caught.

Qualified by run 53031390125, dispatched on the branch at `c6bdbd6`: all 47 jobs and the host gathers passed on Windows and Linux.

Remaining for #95: the invalid-input matrix per reader; schemas for stats, pool and comparison; Draft 2020-12 `prefixItems` and conditionals; the checks beyond JSON Schema; and the XML declaration difference between `Reports.cs` and `reporting.py`.

### Schemas for the derived files (#95, slice 2)

`spec/stats.schema.json`, `spec/pool.schema.json` and `spec/comparison.schema.json` state the three files that no schema covered. They use `prefixItems` for an interval's two ends and 16 conditions for fields that depend on each other. The contract lists what they relate and the relations no schema can state.

How it is tested:
- `python/tests/test_outputs.py` validates every kind of file the writers produce: 12 statistics, 12 pools that cover every assurance reason, and 30 comparisons that cover every method and verdict, unpaired and paired.
- It also validates the files as `report` and `report_pool` write them, and the 20 derived files of the committed live results.
- It checks that the written fields follow the schemas' order. With `before` and `after` swapped in the schema, that test fails alone.
- 46 edits that no writer makes are refused, each valid before its edit. A test removes each condition in turn and requires one of them to pass, so every condition is needed.
- `conformance/compare.py` validates every `stats.json`, `pool.json` and `comparison.json` in `same_files`, which every command-line comparison of the three runtimes calls.

No writer or reader changed, so there are no mutation controls: the conditions' own control is that removal test.

The XML declaration item was already resolved (the issue comment says why). Remaining for #95:
- the invalid-input matrix per reader, after the v3 freeze gives it a corpus (done in slice 3 below, on today's formats);
- the enumerated checks of the records beyond JSON Schema.

### The invalid-input matrix (#95, slice 3)

`conformance/invalid-inputs.json` gives 35 edits of four files that the command line writes to every reader of their kind:
- a broken v3alpha1 run of `experiments/stock/hold.json` and a v1 run of `experiments/refund.json`, read by `replay`, `report`, `compare` and `pool`;
- a depth-1 search of `experiments/stock/hold.json`, read by `verify-search` and `compare-search`;
- a semantic run of `experiments/semantic/refund.json`, read by `semantic verify`.

An edit is structural (`set`, `swap`, `repeat`, `wrap`) or textual (`text`, `bytes`, `append`, `whole`). A structural edit must change the document and a textual one must find its text, so no case passes unedited.

Decisions:
- The issue's "impossible change categories" became impossible outcome, arm and verdict values, the categories that a record and a search state. Its "wrong decision order" became two decisions that differ, swapped. An early probe swapped two identical decisions, which changed no byte, and that is why edits must now change the document.
- Each reader must exit 2, write one line on standard error that starts `perturb: `, print nothing on standard output and create no output folder. The message is not compared: C# words some refusals differently ("Check the experiment schema and target capabilities", or a System.Text.Json converter's message), and messages are not contract.
- The matrix runs on today's v1 and v3alpha1 files rather than waiting for the v3 freeze (#96). A frozen corpus adds bases, not cases.

Before this slice, a probe ran every case against the three command lines, and all three already refused each one: exit 2, empty standard output, no folder. No reader changed. The matrix now pins that behaviour:
- `python/tests/test_invalid_inputs.py`, `dotnet/Perturb.Tests/InvalidInputTests.cs` and `typescript/test/invalid.test.ts` write the bases with their own command line and run 40 tests each: 35 cases, four unedited bases and a self-test of the edits.
- The unedited base passes every reader with exit 0, 1 or 3, the negative control.
- `verify_invalid_inputs` in `conformance/compare.py` gives the edits of the Python command line's files to the three command lines: 339 refusals and 33 unedited runs, in 83 s locally with four workers. The unedited runs must end with the same exit code in the three.

Nine mutation controls, three in each runtime, create the output folder after the pool, comparison or report claim, before the input is read; run by hand, each fails the new suite (Python 1 failed with `-x`, C# 24, 8 and 24 of 40, TypeScript 24, 8 and 24 of 40). `InvalidInputTests` joins the C# `ORACLE`. The TypeScript controls are caught in the second wave, because `cli.ts`'s first wave does not hold the `invalid` suite.

The TypeScript suite runs the command line in its own process: each case imports `dist/src/cli.js` under a new query string, which runs `main` once, with `process.argv`, the working folder and the string writes to standard output and error swapped for the call. Spawning a process per reader took 27 s alone here, and in the quick gate's parallel `npm test` it passed the 60-second limit per file and pushed `cli.test.js` past it too. In its own process the suite takes 4 s, and the three mutants still fail 24, 8 and 24 of its 40 tests. `conformance/compare.py` still spawns the TypeScript command line for every case.

Alongside: pull request #104's Windows `adapter-mutations` baseline failed `test_proposal_rejected[chat]` with an `IndexError`. Its run with a 250 ms deadline expects the treatment, which waits forever, to end at the deadline, but on the loaded runner the control passed 250 ms first, so the run stopped after the control and had no treatment row. The deadline is now 2,000 ms, and the test first requires two rows, naming their issues. The test passes in 16 s for both APIs.

Remaining for #95: the enumerated checks of the records beyond JSON Schema, and the v3 corpus of #96 as more bases.

### Reader rules (#95, slice 4)

The "Reader rules" section of the [contract](../spec/contract.md#reader-rules) lists what a reader enforces beyond the JSON Schema, in 22 rules:
- `V-LEX-1..5`: UTF-8 without a byte order mark, one JSON text, unique members, integer syntax and integer range;
- `V-SHAPE-1..6`: a known version, the exact fields, JSON types with `null` only where the schema allows it, bounds, categories, and labels and manifest text of at most 128 characters;
- `V-REL-1..8`: the design matches the definition; the rows come in trial and arm order; the event sequence and its links hold; `Passed` if and only if there is no issue; the decisions and the verdict and assurance hold; a replay under the numbered rules gives the same record; records compared or pooled come from one executable definition;
- `V-HOST-1..3`: registrations in ordinal order, a design that fits them, and only registered operations called or committed.

`conformance/invalid-inputs.json` now has 62 cases, sorted by the `rule` each names. There are 27 new cases and a `remove` edit, which the three suites and `conformance/compare.py` apply alike; a check over the Python command line's bases gives identical bytes from the suite's editor and `compare.py`'s for all 62. Before the cases were written, a probe gave each new case to the three command lines, and all three refused it with exit 2, so no reader changed. `conformance/fitness.py` gains `check_reader_rules`, which requires:
- each rule defined once;
- every cited `V-` rule defined;
- a case for every rule;
- a defined rule named by every case.

Its negative control drops the cases of one rule and expects exactly that problem.

Mutation controls leave out one check at a time, and each was caught by hand before it joined the list:
- **Python, 15:** BOM, duplicate members, an integer written as a float, the integer range, `null` for an object, unknown fields, manifest entries, the label pattern, manifest text, the record's name, the arm order, the trial count, the sequence, the verdict and the compared designs. Each fails the suite with an `AssertionError`.
- **TypeScript, 16:** the same 15 and trailing data after the JSON text. Each fails the suite; the trailing-data mutant fails one of its 67 tests.
- **C#, 13:**
  - lexical and shape: a BOM stripped before deserializing; `AllowDuplicateProperties`; the metric range; `UnmappedMemberHandling.Skip`; 41 manifest entries; a space in the label pattern; 129 characters of manifest text;
  - relations: the name; the arm order; the trial count; the sequence; the verdict; the designs in `Statistics`.
  - Each fails one to three of the 67 tests.

Decisions:
- The rules use the prefix `V-` so that `fitness.py`'s gate over the reference oracle's numbered `R-` rules does not count them.
- Some rules have a case but no mutation control in a runtime, because a second check refuses the same input and a mutant of the first survives:
  - V-LEX-2 in Python: the standard library parser refuses trailing data;
  - V-LEX-2 and V-LEX-4 in C#: System.Text.Json refuses trailing data and a fraction for an `int`;
  - V-SHAPE-3 in C#: `RespectNullableAnnotations = false` survived, because later checks refuse the `null`;
  - the version, outcome, kind and issue categories, the design version, call links, issues and evidence, and pooling, in every runtime.
  - Earlier controls already cover V-REL-5 (the number of decisions) and V-HOST-1..3 (sorted registrations, a design that fits, registered operations).
- A record without a verdict is accepted, because `verdict` and `assurance` are optional in the schema; only a verdict that differs from the one the rows give is refused.
- V-REL-8 states the tests that `compare` and `pool` already apply, not a new one: compared records come from one executable definition, and pooled ones from one definition apart from its seed.

The three suites pass 67 tests each, fitness passes, and all 2,228 mutation targets in the Python, C# and TypeScript lists occur exactly once.

Remaining for #95: the v3 corpus of #96 as more bases, which [the freeze](#the-freeze-of-perturbdevv3-96-slice-c) added.

### Synchronous Python agents (#90, pull request #109)

Decision ([ADR 0076](adr/0076-synchronous-python-agents.md)): a Python agent built on `openai.OpenAI()` and plain `def` tools runs under an experiment without being rewritten as async. `perturb.adapters.sync.scenario(fn)` and `perturb.adapters.sync.send(fn)` run a plain function in a daemon thread of its own per arm, with a copy of the caller's context; `attach` still calls an unwrapped `send` on the event loop. `instrument` and `wire_tools` accept `def` tools, and `FaultTransport` and `ScriptedModel` implement `handle_request` for synchronous httpx clients. A worker asks the loop for an answer throughout its wait, so a loop blocked past the arm's deadline ends the arm as Infrastructure Error instead of hanging it. This is Python only: C# supports synchronous work through `Task`, and TypeScript has no separate synchronous agent model. No record, definition or schema changes.

The merge with main joined it to the recorded model of #86. `RecordedModel` now answers `handle_request` too, with the same recorded turns and provider errors, and reads no request body on either path; `FaultTransport` sets the model attempt before a synchronous client's request, whose body runs in a copy of the arm's context. A new test drives a synchronous client through a provider error, its retry and the next turn; it fails without the override, and a new mutation control that makes the synchronous path read the body is caught. The synchronous twin of `samples/first_agent.py`, broken and fixed under one definition, gives the records of the asynchronous one.

### Predeclared campaigns (#88, pull request #111)

Decision ([ADR 0078](adr/0078-predeclared-campaigns.md)): `pool` cannot tell that a run was omitted, and its seed-based pairing does not establish that two runs did the same task. A campaign declares its population and rate criterion before outcomes are read. `plan-campaign` expands task aliases, then replicates, then trials, each task and replicate group taking the definition's seed plus its index; `verify-campaign` binds each record's manifest (`campaign`, `task`, `replicate`, `system`, `revision`, `dataset`) to a planned cell and counts missing, duplicated, mismatched, unexposed and excluded cells as non-passes, so 59 clean treatments cannot pass when a planned cell is missing. `compare-campaign` pairs two campaigns by `(task, replicate, trial)` and refuses different key sets with exit 2. [`conformance/campaign.json`](../conformance/campaign.json) holds the shared vectors, and Python, C# and TypeScript write the same bytes. `live.py --campaign PLAN` runs only the plan's complete groups, tested offline with the scripted model.

The merge with main ordered the commands `plan-campaign`, `verify-campaign`, `distill`, `migrate` in all three command lines and their shared argument vectors, and gave the reference host's manifest `"model": "recorded"` for a distilled definition, as on main. It also made three mutation targets unique again: the `compare-search` claim of the C# and TypeScript command lines, which `compare-campaign` repeats, and the distillation's invocation count in `reporting.py`, which #104's baseline calls repeat on main; the retargeted Python control still fails `test_distill_corpus.py`.

Remaining for #88: the owner's live gate of 12 cells (three experiments, two deployments, two languages, at least 708 clean treatments), which needs an authorized live run.

### Parallel and resumed searches (#85 part A, pull request #107)

Decision ([ADR 0074](adr/0074-parallel-and-resumed-searches.md)): parallelism and resumption are run options and are not recorded in `explore.json`, so they cannot change a search's result. Up to `--parallel` candidates (1 to 64) run at once, and their results commit in proposal order; a buffered result that turns out to be a superset of a committed finding is discarded at commit time, so size, stop and budget cuts count the same candidates as a serial run. `--resume` replays a verified `v3alpha1` `explore.json` whose design, registrations, target, variant, depth and tried-alone operations match, and a harness resume also needs equal fingerprints of the host's `workload` and prompt, which its searches record as `harness.workload` and `harness.prompt`; `gate` refuses `--resume`. The output folder is claimed before inputs are read. Python, C# and TypeScript tests compare `parallel=8` with `parallel=1` bytes at each cut and replay the record through each reader; reference application A, naive and enforced, gives the same bytes with `parallel=8` and when stopped at 20 candidates and resumed. [`conformance/parallel-search.json`](../conformance/parallel-search.json) and a `conformance/compare.py` case hold the three command lines to one result.

The merge with main kept the campaign and distillation options beside `--parallel` and `--resume` in the three command lines; a search still refuses a definition with a recorded script, because its arms run without a binding.

### Search halt and the work budget (#85 part B)

Decision ([ADR 0086](adr/0086-search-halt-and-work-budget.md)): `--work` bounds matching site/effect proposals before pruning, including the drain, independently of `--budget`. A fresh `v3alpha1` search defaults to unlimited work. It records an explicit limit and names a cut with `halt`. The placement counts describe the examined prefix, not an estimate of an unseen tail. A stop can interrupt enumeration (`stoppedAt`); a stop already latched finishes at most the current 128-proposal page. Lookahead cannot get a page ahead. A resume inherits the limit unless given another covering the verified proposal count. An aborted, undecided control counts as `stop` and reruns. Other non-passing controls have no `halt`.

Before the change, a budget-cut `refund-gate` search lacked its reason in all three SDKs. [`search-halt.json`](../conformance/search-halt.json) exercises 11 cuts and controls with one and eight workers, replay and continuation, 17 forgeries and seven invalid work values. At depth one the seventh of eight placements loses the committed refund's reply: the ledger shows two refunds with the broken agent, one with the fixed agent. At six both are incomplete. With 50 calls, a stop after candidate one counts 128 of 200 proposals: one attempted, 63 stopped, 64 incompatible. The size test lowers the byte limit to 4,000. The first drain-limit mutant survived until a vector ended its allowance exactly on a pending placement instead of an incompatible one.

Existing vectors: [`arguments.json`](../conformance/arguments.json) adds five CLI grammar and refusal cases, and [`host.json`](../conformance/host.json) five host grammar and range cases. No golden trace or corpus changed. The `v3alpha1` budget boundary vector checks selected counts on a freshly written record; the encoding vector is a field-order example, not a replayable record. Existing complete searches without `work` keep their bytes and the exact size threshold. Older cuts missing `halt` must be rerun.

Verification: the 24 new mutation controls were applied one at a time and all failed their targeted test after compiling where needed; the restored tests passed. All 2,532 mutation targets matched once. The [`api.json`](../conformance/api.json) review found only the intended additions, including C# overloads preserving the earlier signatures. `python conformance/fitness.py` and the isolated `compare.verify_search_halt()` passed. Each CLI resumed another runtime's six-proposal cut to the uninterrupted eight-proposal bytes. A stock search at `--work 24 --budget 9 --alone stock` counted nine candidates, six excluded by `alone`, four incompatible and five left by the candidate budget in all three CLIs. The comparison reports agreed byte for byte.

On Windows, the first quick run hit `WinError 5` replacing `stats.json` in an unrelated verdict test. That test passed unchanged in a fresh folder. `python scripts/qualify.py --quick` then passed in 645 s (Python 2,554 plus six DIY tests, .NET 2,196 with one opt-in large checkpoint test skipped, TypeScript build and tests passed). Hugo and `python site/check.py` verified 141 pages. The next acceptance test is full hosted CI, including the complete mutation and differential gates; no full local gate or live agents ran.

Follow-up after [the TypeScript harness](adr/0087-typescript-attach-harness.md) landed: `HarnessExploreOptions.work` is the only additional public declaration. `explore`, `accept` and `gate` forward `--work` per case. Leaving it out preserves a saved limit; raising it still requires matching workload and prompt fingerprints. The summary distinguishes an interrupted proposal count from a known pending total. Before the fix, the five shared host cases and five new tests failed. `node --test dist/test/harness.test.js` (132) and `node --test dist/test/host.test.js` (56) passed. On both shop cases, proposal seven lost the reply after commit: the retrying clerk charged twice, the corrected clerk once. Eight new controls and the two retargeted grammar controls compiled and failed their selected tests. All 2,694 mutation targets matched once. The rebased branch passed `python scripts/qualify.py --quick` in 249 s (Python 2,556 plus six DIY tests, .NET 2,198 with one opt-in test skipped, TypeScript build and tests passed).

### Generated reader inputs (#94, part)

`conformance/readers.py` edits the records, searches and definitions that the Python command line writes, from a seed, and gives each edited file to every reader of its kind in the three command lines: `replay`, `report`, `compare` and `pool` for the `run` and `v1` records, `verify-search` and `compare-search` for a search, `semantic verify`, and `validate` and `run --dry-run` for `experiments/stock/hold.json` and `experiments/refund.json`. The three must decide alike: the same exit code; on a refusal one line on stderr that starts `perturb: `, nothing on stdout and no output folder; otherwise the same standard streams and the same files apart from the manifest. A mutant either makes one to three structural edits (remove, replace with a value of another type or at an integer edge, change a number or a string, add a member, repeat, swap or cut array elements) or one textual edit of the base's bytes (truncate, insert a byte, write a member twice, indent). Each base's first twelve mutants apply each operator once, so none depends on the seed. Each unedited base is the negative control and must not be refused. A disagreement leaves its input and the three answers in `artifacts/readers`.

Measurements on Windows: seed 94 with 72 mutants, 186 decisions (33 exit 0, 8 exit 1, 141 exit 2, 4 exit 3) in 150 s, and seed 2027 with 96 mutants, 249 decisions: all alike. With Python's duplicate-key check removed in a scratch copy, the forced duplicate mutant of the `run` base split every reader, Python 1 against 2 and 2. A float accepted where Python requires an integer went unseen in 40 mutants, because the fields that took one are refused by other rules (a sequence number must equal its position). The gate runs 96 mutants with seed 94 in the hosted `checks` job, after the sweep.

The mutation gate now matches each caught mutation of a core to the tests that failed on it and classifies every other outcome (`_pytest_outcome`, `_tap_outcome` and the C# trial in `conformance/mutations.py`). The kill rules are unchanged: Python needs exit 1 with an `AssertionError`, C# exit 1 with a failed test among as many results as the unchanged tree, TypeScript exit 1 with a failing top-level test after a clean build. What changed is the report. A caught mutation's log line names up to three failing tests, and `artifacts/mutations/<runtime>-<K>of<N>.json` lists them all. A mutant that is not caught fails the gate as `survived`, `compile error` (pytest could not collect the package, `error CS`, or a failed TypeScript build), `crash` (tests failed but not on an assertion, or no results were written), `missing tests` (fewer C# results than the baseline) or `no tests`, instead of as a bare assertion on the output. On real pytest and `node --test` output, the classifiers gave caught, survived, crash, compile error and no tests as intended.

### A fresh session implements the rules (#94, part)

A new session with no repository history wrote an interpreter of the workload scripts from [the contract](../spec/contract.md), its schemas, the scripts and one case, `time-gather/c1/v3`. A scorer compared its records with [`oracle.json`](../conformance/oracle.json). The session scored 19 of the 19 `R-CUSTOM` and `R-TIME` cases at the first attempt. With the vectors it scored 158 of all 159 cases, then 159 after one fix. The scorer loaded the module without registering it in `sys.modules`. On Python 3.13, `from __future__ import annotations` with `@dataclass` then failed at import, and the session removed that line without changing any logic.

The session reported six places where the contract had left it to guess. Each guess matched [`oracle.py`](../conformance/oracle.py), which shows the gap was in the wording:
- A read's `unchanged` raises `Unchanged` only when the replacement equals the read's own value. Its one failing case needed this.
- A call records its selected injections in definition order, whatever their phases.
- One sleeping gather member wakes at a time, and it runs before the next one wakes.
- A second `defer` waits behind both the earlier deferred member and any sleeping member.
- The compact format of the vectors was written nowhere.
- The grammar of the scripts was written nowhere.

R-CUSTOM-2, R-TIME-3 and R-GATHER-2 now state those three rules. [`conformance/scripts/README.md`](../conformance/scripts/README.md) now states the script language, `unchanged` included, and the vector format, and the contract links it. Every loader reads only `*.json` from that folder.

### A signal does not excuse a sleeping call's injections

The hosted sweep, `generate.py --sweep 10000` with seed 32, failed on Windows for `7482ba8`: all three readers accepted the R-SCHED-7 forgery of `time-gather/w583/v3`. Two members each wait 5 ms and call `work`. Rule 1 delays the first call by 1 ms, and rule 2 times out both calls (limit 2). The second member's timeout escapes, so the arm ends `unhandled`. The forgery drops the timeout that the first call owes when it wakes at 6 ms. A gather raises only after every member has finished (R-GATHER-4), so no run writes that record. The readers checked what a sleeping call owes only for a completed arm. The `unhandled` branch returned before that check. The earlier failures on the same `checks` job had hidden the case since #113.

That fix refused a row ending `unhandled` while a sleeping call still owed an injection. It still excused all other outstanding events; [w4862](#a-gather-finishes-before-its-signal-escapes) below corrects that assumption. [`concurrent.json`](../conformance/concurrent.json) gained `owed-injection-dropped-by-a-signal`, which drops the owed timeout of `owed-injection-after-wake` and states the row as `unhandled`. Before the change, Python accepted it with the verdict `violation`. Each SDK's mutation control, which points the check at another issue, failed that forgery: pytest with an `AssertionError`, xUnit `ForgeryVectors`, and the TypeScript suite with `not ok 1 - concurrent.json` after a clean build. The Python reader passed all 11,458 tests of the sweep. C# `ConcurrentTests` passed 32 tests and TypeScript `concurrent.test.js` passed 33, the w583 case included.

### Reference rules for facts (#94, slice 2)

The [contract](../spec/contract.md#numbered-rules) numbers 17 rules for facts ([ADR 0088](adr/0088-reference-rules-facts.md)), and `conformance/oracle.py` computes from them, without an SDK, the facts and decisions of every row:
- `R-FACT-1` to `-9`, recording: which definitions keep facts and which rows keep none, what a host may state, the 64-fact limit, seals, ranges, no fact after its seal, the anchor, and the call, which is 0 outside an operation and for a task that outlives its own;
- `R-FACT-10` to `-17`, deciding: complete and open histories, `count`, `permits` and `reconciled` with each of their 11 reasons, and `check-N` and `missing-N`.

Decisions:
- The rules restate the contract and what the three engines do. No engine or reader changed, and no engine disagreed with the contract or with another.
- The contract left two behaviors open that the engines share, and now states them: a `count` below its `min` without a `max` is `open` while its history is, and a fact that states an anchor, a call or an impossible slot is a host defect also where no facts are declared.
- Workloads gain an `observe` step, `inside` for what an operation's action, a replaced read or a custom handler reports, `spawn` and `join` for a task that reports during or after its operation, and `"commit": "unknown"`. The issue lists `spawn`; `join` makes its order independent of timing. All four interpreters refuse unknown fields and misplaced steps before a script runs, and [`conformance/scripts/README.md`](../conformance/scripts/README.md) states the new steps and how a vector writes facts and decisions.
- A script only reports facts. The declarations, checks and seals come from the definition, so the definition decides whether the same fact is admitted and whether the same history is complete.

What was tested:
- 86 new cases (56 curated, 30 sampled) over five new workloads, and 57 new forged records. `conformance/oracle.json` now holds 245 cases and 135 forgeries; its 159 earlier cases are unchanged. Every rule has a case that its mutant in the interpreter changes, and `fitness.py` requires it.
- Python, C# and TypeScript wrote every expected record, and their readers refused every forgery.
- Each of the 17 rules was broken in one engine at a time, 51 runs in all. Each run failed that engine's oracle test.
- A rule has one mutant but several clauses, so 20 more wrong clauses were applied to the Python engine alone, such as an exclusive `max`, an ignored `scope` and a seal that closes no `revoke` role. One survived at first: the workload reported the seal with a slot before the same seal without one, so the second-seal rule hid it. It now reports another seal, and the vectors catch all 20.
- `COMMON_MODE` gains `R-FACT-3`, `-9`, `-11`, `-13` and `-16`, and each entry names the case that must catch it. Each was applied to each engine alone, and all seven at once to each engine: the named cases failed every time.
- The gate also needs `compare.py` to stay green under all seven at once. A scratch copy of the Python engine with these edits gave the same result as the plain engine in 95 runs, replays, searches and reader checks of the definitions with facts that `compare.py` uses. The gate itself has not run yet: the hosted `checks` job runs it.
- Two local sweeps passed in the three suites: 1,000 sampled cases over every workload with 938 forgeries, and 1,500 over the fact workloads alone with 1,318. The release sweep of 10,000 runs in the hosted `checks` job.

What remains for #94 follows slice 5, below.

### Reference rules for relations and sampling (#94, slice 3)

The [contract](../spec/contract.md#numbered-rules) numbers 19 more rules ([ADR 0089](adr/0089-reference-rules-relations-sampling.md)), and `conformance/oracle.py` computes from them the decisions, outcomes and assurance that the three engines must record:
- `R-REL-1` to `-10`: `agrees` and `changed` in a control and a treatment, absent operands, goals, the claims of `committed`, the calls that `calls` counts, and what an arm that the call cap stopped records;
- `R-SAMPLE-1` to `-9`: a declaration changes no arm, which runs have an assurance, its bound and the treatments it needs, which treatments it evaluates and fails, its verdict and reason, and the record's verdict.

Decisions:
- `exhausted` is in `R-REL`, because only a broken `calls` check gives it. The chance draw stays `R-SCHED-5`. `evaluator` and `attested` checks run host or SDK code and stay out, as do pools and comparisons, which are made from records.
- Workloads gain two steps. `attempt` stores the running operation's call, which a metric can claim for `committed`, and `omit` leaves a metric out of what the arm returns, which a treatment can miss only after its control supplied it.
- No engine or reader changed, and no engine disagreed with the contract or with another. The contract called `agrees`, `changed` and `evaluator` checks "v1 only" although `v3alpha1` accepts them, and it did not say that a declaration changes no draw and adds no trial, or that a reader accepts an `Aborted` arm that broke a budget at the cap. It now does.

What was tested:
- 98 new cases (68 curated, 30 sampled) over four new workloads, and 88 new forged records. `conformance/oracle.json` now holds 473 cases and 300 forgeries; its 375 earlier cases are unchanged. Python, C# and TypeScript wrote every expected record on the first run, and their readers refused every forgery.
- Six of the cases join this slice to slice 5: calls that an outage ended spend a budget and exhaust an arm, a late and a redelivered request claim their own call in `committed`, one that stays held claims none, and an outage that failed a call counts as applied in the assurance.
- Each of the 19 rules was broken in one engine at a time, 57 runs in all, and again after slices 4 and 5 were merged, through the 61 controls behind these rules. Each run failed that engine's oracle test.
- 49 more wrong clauses were applied to the Python engine. The first vectors missed four: another operation's unknown effect, a failure without a tolerance, `required` in floating point (a tolerance of 7000 at a confidence of 9100 needs two treatments, and floating point asks for three), and one that changes nothing. New cases catch the first three.
- `conformance/mutations.py` gains 41 controls, so that each of the 19 rules has one in each engine, and six `COMMON_MODE` entries: `R-REL-2`, `-4`, `-6` and `-10`, and `R-SAMPLE-3` and `-5`. Each of the 19 entries that `COMMON_MODE` now holds was applied to each engine alone, and all 19 at once to each engine: the named cases failed every time, with 97 failures in each engine for all 19.
- The gate also needs `compare.py` to stay green. A copy of the Python engine that logs each decision where one of these mistakes would differ stood in for the three command lines, and every function of `compare.py` but `verify_record_bounds` ran against it, one at a time. It never logged one of the six. That was before slices 4 and 5 were merged, which changed neither `compare.py` nor these decisions. The gate itself has not run yet: the hosted `checks` job runs it.
- Two local sweeps of 1,500 sampled cases each, with 3,771 forgeries, passed in the three suites. A quarter of the other workloads' definitions now relate metrics, bound calls or declare sampling, so 843 of the 3,000 cases reach the new rules, over all 35 workloads, 190 of them beside late, redelivered or failed calls.

### A report waits out a brief hold on Windows

Windows jobs failed now and then while a command replaced an output file: C# exited 2 from `File.Move`, and Python raised `PermissionError` with WinError 5. Windows refuses to rename over a file that another process holds open without delete sharing, as a virus scanner or the search indexer may for a moment after the file was written. The three runtimes now try such a replace again after 10, 20, 40, 80, 160, 320 and 640 ms, 1.27 s in all, and then fail as before. Elsewhere, and for any other error, the first refusal is final. The retry covers every report file and the file that `migrate` rewrites.

Decisions:
- A held file is Python's `PermissionError`, C#'s `UnauthorizedAccessException` or an `IOException` with Windows error 32 or 33, and Node.js's `EPERM`, `EACCES` or `EBUSY`.
- The waits are internal and not configurable. A hold longer than 1.27 s is not brief, and the command still fails with the system's error.

What was tested:
- Each SDK tests the retry with a fake move: two refusals and then success, a hold that outlasts every wait, an error that is not a hold, and the same refusal on another system.
- On Windows, Python and C# also hold the real file open without delete sharing, release it after 100 ms and write a report over it. Node.js opens files with delete sharing, so TypeScript has only the fake.
- Each SDK's mutation control, which gives up at the first refusal, fails these tests: pytest with an `AssertionError`, xUnit with both tests failed, and the TypeScript suite with `not ok 3` after a clean build.

### Reference rules for search (#94, slice 4)

The [contract](../spec/contract.md#numbered-rules) numbers `R-SEARCH-1` to `-17` ([ADR 0090](adr/0090-reference-rules-search.md)). [`search_oracle.py`](../conformance/search_oracle.py) imports only the standard library and the run oracle. It computes the `v3alpha1` search in commitment order, including any supersets a parallel worker must discard. The three suites compare the decoded record apart from `perturb.*` provenance, then replay it with the reader behind `verify-search`. Serial cases also count script invocations so rerunning a saved prefix cannot pass unnoticed.

Decisions:
- The baseline contains only the original controls. The optional second workload supplies trial two in both arms, so a script can vary its sites and ordinals or first show a failure in that trial.
- A registered kind costs work in its automatic position even without an offer. An explicit declaration proposes it separately, without needing an offer; a fitting set is not also incompatible. Passing candidates below depth that hold no `alone` fault contribute their frontier even at the budget, and their later trials even with no further site.
- A stop or work limit can interrupt the drain. Count the pending sets under the reason they could not run, not the reason the count stopped. A resume inherits omitted work and starts before that old drain. A file alone cannot show the prior search or the size of an unrecorded candidate; those rules have execution tests but no forgeries.

What was tested on Windows:
- `python -X utf8 conformance/generate.py --search` wrote [52 searches](../conformance/search-oracle.json) (40 curated and 12 sampled over 14 scripts, 204 recorded candidates and 23 findings) and 15 forged searches. `python -X utf8 conformance/generate.py --check --oracle-only` reproduced both files, including the unchanged 245 run cases. Under `experiments/explore/refund-gate.json` the broken workload refunded twice, one finding in 11 candidates, and the fixed workload passed all 17. With work six, no finding; with seven, the broken agent's finding survives the cut.
- `search/late-identity` and its forgery check failed first in TypeScript. The search key omitted `calls`, merging waits for one and two later calls. At depth and budget one, it counted six eligible and five pending instead of seven and six. Python and C# already distinguished them. The TypeScript writer and reader now use the complete key; no schema or public API changed.
- `dotnet restore dotnet/<project> --locked-mode` for `Perturb`, `Perturb.Cli`, `Perturb.Tests`, `Perturb.Extensions.AI` and `Perturb.Extensions.AI.Tests`; inside `typescript`, `npm ci --ignore-scripts --no-audit --no-fund` and `npm run build` (Node.js 22.23.2).
- `python -X utf8 -m pytest -q -p no:cacheprovider -p loopback python/tests/test_search_oracle.py`, `dotnet test dotnet/Perturb.Tests --no-restore -m:1 --filter "FullyQualifiedName~SearchOracleTests"` and, in `typescript`, `node --test dist/test/search-oracle.test.js`: 67 passed in each runtime. `python -X utf8 conformance/fitness.py` and `python -X utf8 site/check.py --paragraphs` passed. The mutation target scan found 2,777 targets and no stale or ambiguous match.
- `python -X utf8 scripts/qualify.py --quick` passed in 227 s on Python 3.12.16, .NET SDK 10.0.405 and Node.js 22.23.2: 2,790 Python tests and 6 DIY tests, 2,428 C# tests (the opt-in 4.5 GB checkpoint test skipped), the TypeScript suite, formatting, lint, types, fitness, vector freshness and documentation checks.
- All 52 expected records validated against `spec/explore.schema.json`. The two refund searches also matched `conformance/explore.golden.json` in order, verdicts and placements. `python -X utf8 -m perturb.cli`, `dotnet dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll` and `node typescript/dist/src/cli.js`, each with `verify-search FILE`, returned the expected verdict codes on the 14 originals with forgeries and refused all 15 forgeries each (exit 2, one diagnostic, no standard output).
- In isolated copies, one rule at a time, the same selections caught all 51 controls, 17 per runtime, with a clean TypeScript build before each test. The new `COMMON_MODE` edits separately failed these counts, including reader tests:

| Rule | Required case | Python | C# | TypeScript |
|---|---|---:|---:|---:|
| R-SEARCH-10 | `search/later-finding` | 2 | 2 | 2 |
| R-SEARCH-12 | `search/registered-work` | 2 | 2 | 2 |
| R-SEARCH-15 | `search/resume-inherit` | 1 | 1 | 1 |

With all ten common-mode edits together, 46 individual tests failed per SDK, including every named case (TypeScript also marked two suites failed). The combined selections added `python/tests/test_oracle.py`, `FullyQualifiedName~ScriptTests` and `dist/test/oracle.test.js`, respectively. This was not `mutations.py --common-mode`: proving that `compare.py` stays green on those edits, the full mutation matrix and the full sweep are for hosted CI.

Remaining for #94: the parallel work on `R-REL` and `R-SAMPLE`, execution of outages, late requests and redelivery in the run interpreter, and wider sampling including custom kinds. The search interpreter counts placements of those three effects in a drain but refuses to execute them. The scripts make no adapter offers. Worker timing and cancellation remain native tests, not claims made by the serial model.

### Reference rules for effects (#94, slice 5)

The [contract](../spec/contract.md#numbered-rules) numbers 24 rules for three `v3alpha1` effects: `R-LATE-1` to `-9`, `R-REDELIVER-1` to `-6` and `R-OUTAGE-1` to `-9` ([ADR 0091](adr/0091-reference-rules-effects.md)). The search interpreter now runs these candidates with the run interpreter. Both remain independent of all SDKs.

Decisions:
- `calls` counts from the injection, `ms` from its timestamp. An admission runs the due requests before its outage transitions. `settle` runs all that remain. Order each group by the original calls, not by injection time.
- In [`late-order`](../conformance/scripts/late-order.json) a timed gather puts the first call's `late` injection last. The first two calls use one ledger key. All three engines gave the commit to the second call and all three readers refused the records. Before the fix each suite failed 16 tests. With just the writers corrected, 16 still failed in each: the readers expected the held and due groups in injection order. Both paths now use admission order. No schema or public API changed.
- A write's optional `again` describes the second delivery's key and receipt; `into` records the reply the agent saw. Neither creates a delivery. An explicit `settle` step calls the SDK. The scripts check the ledger rather than the agent's reply for the number of refunds.
- In the searches, one definition per broken and fixed pair finds the same obligation broken three ways: a late request after two more calls (4 candidates per variant), lost key and redelivery on one call (8 each), and lost reply followed by a 30,000 ms payment outage (33 broken, 36 fixed). Each broken search finds one double refund; each fixed search passes. Losing a reply without a late commit, a depth-one search of the keyless duplicate and a single failed status read are negative controls.

What was tested on Windows:
- `python -X utf8 conformance/generate.py` and `python -X utf8 conformance/generate.py --search` added 11 workflows, 130 runs (64 curated, 66 sampled), 77 run forgeries, 9 searches and 3 search forgeries. The earlier 245 run cases and 52 search cases remain byte-identical. Each new rule has an accepting case and one its interpreter mutant changes.
- `dotnet restore dotnet/<project> --locked-mode` for `Perturb`, `Perturb.Cli`, `Perturb.Tests`, `Perturb.Extensions.AI` and `Perturb.Extensions.AI.Tests`; in `typescript`, `npm ci --ignore-scripts --no-audit --no-fund` and `npm run build`.
- `python -X utf8 conformance/generate.py --check` verified 375 runs and 212 forgeries, 61 searches and 18 forgeries. `python -X utf8 -m pytest -q -p no:cacheprovider -p loopback python/tests/test_oracle.py python/tests/test_search_oracle.py` passed 701 tests, `dotnet test dotnet/Perturb.Tests --no-restore -m:1 --filter "FullyQualifiedName~ScriptTests|FullyQualifiedName~SearchOracleTests"` passed 697 and `node --test --test-reporter=tap --test-concurrency=1 dist/test/oracle.test.js dist/test/search-oracle.test.js` in `typescript` passed 668.
- `python -X utf8 conformance/fitness.py` and `python -X utf8 site/check.py --paragraphs` passed. The mutation target scan found 2,792 targets and no stale or ambiguous match.
- `python -X utf8 scripts/qualify.py --quick` passed in 220 s on Python 3.12.16, .NET SDK 10.0.405 and Node.js 22.23.2: 3,015 Python tests and 6 DIY tests, 2,653 C# tests (the opt-in large checkpoint test skipped), the TypeScript suite, lint, types, formatting, fitness, both vector files and the documentation checks.
- `generate.sweep(1000)` and the run suites in sequence with `PERTURB_ORACLE=artifacts/oracle-sweep.json`: 1,000 runs, 1,246 forgeries, 2,281 Python tests, 2,277 C# tests and 2,248 TypeScript tests passed. The draws included 100 `late`, 75 `redeliver`, 102 `outage` and 78 registered faults (`lost_key`, `crash`, `throttle`, `silent`, `rewrite`).
- In isolated copies, each of the three new `COMMON_MODE` entries failed its named case in each run suite. The counts include reader tests. Reverting the reader's ordering alone also failed 16 tests per SDK.

| Rule | Required case | Python | C# | TypeScript |
|---|---|---:|---:|---:|
| R-LATE-6 | `late-order/c1/v3` | 16 | 16 | 16 |
| R-REDELIVER-4 | `delivery-receipts/c3/v3` | 2 | 2 | 2 |
| R-OUTAGE-8 | `outage-points/c7/v3` | 2 | 2 | 2 |

Remaining for #94: hosted CI still has to check the full sweep, mutation matrix and that the ordinary comparison stays green under the combined mistakes. These scripts use local handlers, not SDK wire adapters or live models. They do not model real deadlines or cancellation.

### The freeze of perturb.dev/v3 (#96, slice C)

Problem: 2.0's evidence carried a preview's name. Registrations, search boundaries, facts that name their call and the byte order each made earlier `v3alpha1` records unreadable, so nobody could keep a baseline or an audit trail in it. A definition could also leave `sampling` out, and the statistics then guessed from the rows whether its trials were samples or repeats.

Decision ([ADR 0092](adr/0092-the-v3-freeze.md)): `perturb.dev/v3` is the last `v3alpha1` with `sampling` required, at 2.0.0-rc.1.
- **Writers.** The three runtimes write `v3` records, searches and comparisons, and `perturb migrate` targets `v3`. The attach harness states `scripted`. An `Experiment` built without a version and the definition that `perturb init` writes stay `v1`, which 2.x keeps.
- **Refusals.** Every command but `migrate` refuses a `v3alpha1` definition, and every reader a `v3alpha1` record or search, before it reads anything else in the file. The three runtimes print the same single line and exit 2:

| File | Line |
|---|---|
| `v3alpha1` definition | `perturb.dev/v3alpha1 was a preview of perturb.dev/v3: run perturb migrate on this definition to write it in perturb.dev/v3` |
| `v3alpha1` record or search | `perturb.dev/v3alpha1 evidence was a preview, and Perturb 1.20 was the last version to read it: run its definition again after perturb migrate` |
| `v3` definition without sampling | `A perturb.dev/v3 definition states its sampling, scripted or independent: add it, or run perturb migrate, which adds scripted` |

- **Readers.** `report`, `compare`, `pool`, `compare-search`, `--since` and `--resume` read `v1alpha1`, `v1` and `v3` where they did before. `replay` and `verify-search` read `v2` as well, with the lines of `semantic verify` and `semantic verify-search`.
- **Corpus.** [`conformance/corpus/v3`](../conformance/corpus/v3) freezes 18 definitions, and the 90 records and 36 searches that the three command lines wrote from them, as [`corpus/v1`](../conformance/corpus/v1) does for 1.0.0. Between them they hold every v3 effect, check, profile, fact and outcome. `conformance/fitness.py` refuses a change to any of the 209 corpus files by its digest in [`SHA256SUMS`](../conformance/corpus/SHA256SUMS).
- **Versions.** `2.0.0-rc.1` in NuGet, npm and the records of C# and TypeScript, `2.0.0rc1` in Python, the form PEP 440 gives it. `fitness.py` maps one to the other and still requires one release everywhere.

**Renamed files.** `conformance/generate.py` and `generate.py --search` wrote `oracle.json` and `search-oracle.json` again; the other files have no generator and were edited. A script parsed each changed JSON file at `d7679aa` and now, and classified every difference by its path:
- `conformance/` (28): `a2a-wire`, `attempts`, `boundary`, `budgets`, `cancellation`, `concurrent`, `encoding`, `explore-same-site`, `facts`, `fault-pairs`, `goals`, `invalid-inputs`, `late`, `mcp-wire`, `migrate`, `moved-findings`, `oracle`, `outage`, `parallel`, `phases`, `profiles`, `reconciled`, `redeliver`, `registered`, `sampling`, `search-oracle`, `sim-ledger` and `unchanged`.
- `experiments/` (21): `attempts/` (`inflight`, `inflight-late`, `inflight-missing`, `inflight-retry`, `other-tool`), `budget/search-down`, `compare/` (`canary`, `canary-rollout`), `delivery/refund`, `domains/` (`lease-expiry`, `lease-short`, `reconcile`), `explore/` (`grounded-archived`, `refund-gate`), `late/` (`refund`, `refund-loss`), `outage/` (`outage`, `outage-20`), `parallel/hold`, `profiles/refund-stale` and `stock/hold`.
- `integrations/agents/` (11): `campaign-ack-loss`, `cut-truncate`, `late-refund`, `late-refund-control`, `malformed-call-v3`, `malformed-text`, `replace-session-lost`, `session-lost-replace`, `task-failed-after-commit`, `task-input-required` and `task-input-required-control`.
- `reference/` (8): `approval/experiments/` (`approval`, `approval-loss`), `delegation/experiments/` (`canceled`, `failed`, `unreadable`, `waiting`) and `retrieval/experiments/` (`fallback`, `lanes`).
- `spec/` (6): the schemas `changes`, `comparison`, `experiment`, `explore`, `run` and `stats`. `typescript/` (2): `package.json` and `package-lock.json`, whose version is the only change.

In 61 of these 76 files the only differences are the version string, in `apiVersion` or in prose, and a definition's new `"sampling": "scripted"`. `oracle.json` has 395 and 359 of them, `search-oracle.json` 219 and 140; no count, event, verdict or digest moved. Two hold the package version. The other 13:
- A `v1` or `v1alpha1` case built on a `v3` base drops the base's sampling: `budgets` (3), `late` (2), `outage` (4), `reconciled` (3), `redeliver` (2), `facts` (2), `goals`, `profiles` and `unchanged` (1 each). Without that it would be refused for its sampling, not for the rule it tests.
- The base of `facts` and five canonical texts of `profiles` state their sampling.
- `sampling`: the definition without sampling is now a refused case with its line, and a `v3alpha1` one joins it. Its run became a `v1` run. Two crash cases now state `scripted`, so `compare` judges them by the exact method: one improved, one insufficient. The `v1` crash case drops its sampling.
- `migrate` and `invalid-inputs` have new cases, below.
- `experiment.schema.json` requires `sampling` in `v3` and says so.

[`conformance/migrate/late.json`](../conformance/migrate/late.json) stays `v3alpha1`: it is `migrate`'s input. The digest that the campaign tests pin changed with the version string; with the old string in its place it is still the old digest.

What was tested, on Windows with Python 3.12.16, .NET SDK 10.0.405 and Node.js 22.23.2:
- **Quick gate.** `python -X utf8 scripts/qualify.py --quick` passed in 206 s: 3,365 Python tests and 6 DIY tests, 3,002 C# tests (the opt-in large checkpoint test skipped), 3,651 TypeScript tests, formatting, lint, types, fitness, both reference files and the documentation checks. `dotnet test dotnet/Perturb.Extensions.AI.Tests -c Release` passed 356.
- **The corpus.** Each suite reads every record and search of the v3 corpus and writes it again byte for byte, and counts the files. `verify_corpus` of `conformance/compare.py` gives each runtime's files to another's command line.
- **Invalid input.** [`invalid-inputs.json`](../conformance/invalid-inputs.json) has 19 more cases, 81 in all, and 7 more bases: four corpus files, a `v2` search and two definitions. `replay` now answers for the `v2` run too. 93 tests in each suite read it.
- **Real preview files.** The command lines of `d7679aa` wrote a `v3alpha1` record, search and definitions. Each command that reads one, in the three new command lines, prints the line above on standard error and exits 2.
- **Random edits.** `python -X utf8 conformance/readers.py --count 200` with `--seed 94` and `--seed 96` made 604 and 602 decisions on 11 bases, four of them corpus files, all alike. The gate's default is 176 edits instead of 96, which keeps 16 for each base.
- **Compared command lines.** These functions of `compare.py` passed alone: `verify_corpus`, `verify_invalid_inputs`, `verify_attempts`, `verify_record_bounds`, `verify_goals`, `verify_migrate`, `verify_semantic_profiles`, `verify_tolerance`, `verify_outage`, `verify_budgets`, `verify_reconciled`, `verify_late` and `verify_profiles`.
- **Mutation controls.** 16 in Python, 15 in C# and 13 in TypeScript are new or changed, and each was seen to fail. They cover the two preview refusals, required sampling in the parser and in `migrate`, `v2` through `replay` and `verify-search`, the recorded script, the rule that `v1` takes no sampling, and C#'s one-line refusal. The scan of every control found 2,893 targets, none stale or ambiguous.
- **Two older defects**, found on the way and fixed: `migrate` dropped the `script` of a distilled definition in all three runtimes, and a C# refusal took two lines when the file named an unknown field with a line break. `readers.py` found the second on a new base; a probe of 722 files then found no other refusal of several lines.
- **API.** The snapshot differs in four constants: `SdkVersion` and `V3` in C#, `SDK_VERSION` and `V3` in TypeScript. Python's snapshot holds no values, so it is the same.

Remaining after this part: what 2.0 drops, which the next section has.

### What 2.0 drops (#96, slice C)

Problem: `perturb.dev/v2` was a second evidence contract beside the run record. In each runtime it had four commands, a runner, a search and a report of its own, for decisions that a `v3` definition naming the profile records with statistics, JUnit, pools and comparisons ([ADR 0028](adr/0028-semantic-profiles.md)). Every change to the engine had to keep both alike.

Decision ([ADR 0092](adr/0092-the-v3-freeze.md)): 2.x reads `v2` and writes none. The removal did not grow beyond the commands and their writers: 22 source files lose 703 lines and gain 75.
- **Gone.** `perturb semantic run`, `explore`, `verify` and `verify-search`; `run_semantic` and `explore_semantic`; `Semantic.RunAsync` with its class, and `SemanticSearch.ExploreAsync`; `runSemantic`, `exploreSemantic` and three types; the tape's check by a `v2` plan; the `v2` report; and the output `semantic` of `claim`. The command lines answer `perturb semantic` as they answer any unknown command.
- **Kept, because something refers to it.** `replay`, `verify-search` and `migrate` read `SemanticPlan`, `SemanticRun` and `SemanticSearch`. `v3` definitions run the profiles' evaluators, simulations and built-in targets, `Tape` over an arm and `ProposalSwap`. `Trial.Observe` calls C#'s `Trial.Capture`, and the harness TypeScript's `Session.recorded()`.
- **Evidence first.** Before the writers went, the three command lines and the Python SDK of `d7679aa`, which call themselves 1.20.0, wrote [`conformance/corpus/v2`](../conformance/corpus/v2): 89 runs and 8 searches, beside the 4 plans that 1.x shipped. They are the 65 shared cases; runs of 2 and 4 trials; arms that a stop, a deadline, a defect and an unhandled fault ended, and one that never made its call; a proposal host without a vendor SDK; the 13 proposal cases through the OpenAI Python SDK 3.72.0; and searches that were complete, cut by their budget, stopped and empty. Each file that the command lines can write came out of all three with the same bytes, and all three verified every file and printed the same lines, which [`semantic-lines.json`](../conformance/semantic-lines.json) keeps. `fitness.py` now guards 310 corpus files.
- **A definition for each plan.** `experiments/semantic` is gone. [`experiments/profiles`](../experiments/profiles) holds `refund-stale`, `grounded-policy`, `delegated-approval`, `pair-preserve` and `pair-change`, each of which exits 1 for its broken variant and 0 for its fixed one. Two of them take the place of the search over `preserve` and `change`: a profile fixes its one fault, so `explore` refuses it.
- **Vectors.** `arguments.json` (55 cases) and `claims.json` (27) lose the cases of the commands and of the output. Each gains four: `perturb semantic` as an unknown command, and rules that only the lost cases had tested. `invalid-inputs.json` takes its two `v2` bases from the corpus and keeps its 81 cases. No other expected output changed.
- **Tests.** What ran a `v2` plan now runs its case as a `v3` definition or reads the frozen run, and the two must decide alike: the 65 simulated cases, the proposal host without a vendor SDK, and the 13 proposal cases through the real OpenAI SDKs in Python and C#. The tests of the commands, of their report and of the tape's own check went with them.

What was tested, on Windows with Python 3.12.16, .NET SDK 10.0.405 and Node.js 22.23.2:
- **Quick gate.** `python -X utf8 scripts/qualify.py --quick` passed in 203 s: 3,502 Python tests and 6 DIY tests, 3,152 C# tests (the opt-in large checkpoint test skipped), 3,741 TypeScript tests, formatting, lint, types, fitness, both reference files and the documentation checks. `hugo --panicOnWarning` built the site and `site/check.py` verified its 147 pages; before that it found two change-log links to headings that this part renamed.
- **The corpus.** Each suite reads every `v2` file, writes it again byte for byte, and requires of `replay` or `verify-search` the exit code and lines of 1.20. `verify_semantic_evidence` of `conformance/compare.py` gives every file to the three command lines and passed alone, as did `verify_profiles`, `verify_migrate`, `verify_output_claims`, `verify_invalid_inputs` and `verify_cli_text`, and `semantic_limits` of `limits.py`.
- **The real OpenAI SDKs.** `adapter_tests` of `conformance/adapters.py` passed alone, on Chat Completions and Responses: the 13 proposal cases give identical records in Python and C#, and each of these command lines replays the other's. Around it, the Python adapter tests passed 549 with the OpenAI SDK 3.72.0, one of them on the commit because it needs a clean tree, and `dotnet test dotnet/Perturb.Extensions.AI.Tests -c Release` passed 330.
- **Random edits.** `python -X utf8 conformance/readers.py --count 200` made 196 edits and 569 decisions, all alike.
- **Mutation controls.** 45 controls named text that changed. 12 moved to the text that now holds their rule. 33 went with the code they changed, the `v2` tape, runner, search, report, arguments and output claim (5 in Python, 4 in C#, 24 in TypeScript). 12 new ones guard the `v2` readers in Python and C#, as TypeScript's 25 on `envelope.ts` do. Each of the 24 was seen to fail. So were the controls whose tests this part rewrote, because a converted test could have stopped catching one: 89 in Python, 75 in C# and 148 in TypeScript, the 24 included, all caught. This found one test that refused a mutant without an assertion, which the Python gate does not count; the evidence tests now assert each refusal. The scan of every control found 2,872 targets, none stale or ambiguous.
- **API.** The snapshot only loses entries: two functions in Python, a class and a method in C#, and two functions, three types and one value of `Output` in TypeScript. It shows no constructors, so Python's `Tape(session)`, which took a second argument, is not in it.

Remaining for #96: the Python import name, which waits for the owner's decision, as do signing and publishing. 2.0.0-rc.1 also needs its live batch. The hosted CI has to run what these two sections do not: the full comparison, the mutation matrix, the adapters' hosts and the 10,000-case sweep.

### A gather finishes before its signal escapes

The hosted sweep on `d7679aa` found `time-gather/w4862/v3`. Replaying just that script's seed-32 draws on the freeze `211a7e7` gave the same rows and R-SCHED-4 forgery, with `perturb.dev/v3` and `sampling: scripted`. All three readers accepted it: one member's timeout escaped and the second member's ineffective `defer` disappeared. R-GATHER-4 requires both members to finish. The [readers](../spec/contract.md#attempt-evidence) now check active and sleeping calls, a loss owed after a commit, an outage's injection and releases, and the call owed after a window transition.

An escaping signal can, however, cancel a separate child's delay ([ADR 0043](adr/0043-cancelled-requests-and-joined-children.md)). Python produced that row both with a plain child call and with the child in its own gather; the old reader refused the latter. A delayed gather call needs evidence that the signal could have come from outside the gather. The rules for stops, deadlines, infrastructure errors and `exhausted` rows are unchanged.

[`concurrent.json`](../conformance/concurrent.json) now has 19 runs and 14 forgeries. Before the fix w4862 and five new forgeries failed in every suite. With that one oracle case and the concurrent suites, 86 Python, 79 C# and 46 TypeScript tests passed. Restoring the parked-only check failed five tests per SDK: pytest assertions, five `Failed` outcomes among the same 2,828 tests of the C# `ORACLE` filter, and `not ok 1 - concurrent.json` after a clean TypeScript build. The seven retargeted controls also failed; the scan found 2,875 targets, none stale or ambiguous.

`generate.py --sweep 1000`, one SDK at a time, passed at seeds 32, 583 and 4862 (1,399, 1,404 and 1,412 forgeries). `python -X utf8 scripts/qualify.py --quick` passed on Windows in 227 s, with the opt-in large checkpoint test skipped. The full sweep remains for hosted CI.

### Progress on the 2.0 issues
Done and pushed, each with tests that failed first in every affected runtime, negative controls, mutation controls and documents: [#47](https://github.com/yoichiozaki/perturb/issues/47) in `502e463`, [#49](https://github.com/yoichiozaki/perturb/issues/49) in `5fc112e`, [#50](https://github.com/yoichiozaki/perturb/issues/50) in `ec6091a` (closed by its commit), [#53](https://github.com/yoichiozaki/perturb/issues/53) in `93b339e`, [#51](https://github.com/yoichiozaki/perturb/issues/51) in `64d46e0`, [#52](https://github.com/yoichiozaki/perturb/issues/52) in `a7b1a1b`, [#54](https://github.com/yoichiozaki/perturb/issues/54) in `57bedcc`, [#48](https://github.com/yoichiozaki/perturb/issues/48) in `ba7f9bb`, [#56](https://github.com/yoichiozaki/perturb/issues/56) in `768c022`, [#55](https://github.com/yoichiozaki/perturb/issues/55) in `fd438d7`, [#57](https://github.com/yoichiozaki/perturb/issues/57) in `057560e`, [#58](https://github.com/yoichiozaki/perturb/issues/58) in `66f485d`, [#59](https://github.com/yoichiozaki/perturb/issues/59) in `5d91009`, [#61](https://github.com/yoichiozaki/perturb/issues/61) in `3383737`, [#62](https://github.com/yoichiozaki/perturb/issues/62) in `ebe3815`, [#63](https://github.com/yoichiozaki/perturb/issues/63) in `a7bf7a3`, [#65](https://github.com/yoichiozaki/perturb/issues/65) in `f8b377e`, [#66](https://github.com/yoichiozaki/perturb/issues/66) in `caeb190`, [#67](https://github.com/yoichiozaki/perturb/issues/67) in `3eac927`, [#68](https://github.com/yoichiozaki/perturb/issues/68) in `a356814`, [#69](https://github.com/yoichiozaki/perturb/issues/69) in `98d0732`, [#71](https://github.com/yoichiozaki/perturb/issues/71) in `ce32160`, the delegated [#92](https://github.com/yoichiozaki/perturb/issues/92) in `dd36914` (pull request #99), the delegated [#64](https://github.com/yoichiozaki/perturb/issues/64) in `cf73ca3` (pull request #101) and the delegated [#60](https://github.com/yoichiozaki/perturb/issues/60) in `5385920` (pull request #98), the delegated [#70](https://github.com/yoichiozaki/perturb/issues/70) in `578f445` (pull request #100; its six C# mutation controls were caught by hand after the merge, and `Check.Arm` from #72 passes through the factory because nulls are not written).

#72 is done in four parts: goals in `771a560`, operations tried alone in `e046e94`, search reports in `98e124a` and harness cases in the commit that follows them. [#73](https://github.com/yoichiozaki/perturb/issues/73) followed in `bec708a`, [#74](https://github.com/yoichiozaki/perturb/issues/74) in `1cf5db7`, [#75](https://github.com/yoichiozaki/perturb/issues/75), measured and kept as a limit, in `47477a3`, [#79](https://github.com/yoichiozaki/perturb/issues/79) in `713d17f`, [#76](https://github.com/yoichiozaki/perturb/issues/76) in `35e85fb`, [#77](https://github.com/yoichiozaki/perturb/issues/77) in `bc56d0d` [#78](https://github.com/yoichiozaki/perturb/issues/78) in `59882a4`, [#91](https://github.com/yoichiozaki/perturb/issues/91) in `1796a9b`, [#80](https://github.com/yoichiozaki/perturb/issues/80) in `07dc86e`, [#81](https://github.com/yoichiozaki/perturb/issues/81) in `c54dcb1`, [#82](https://github.com/yoichiozaki/perturb/issues/82) in `373a473`, [#83](https://github.com/yoichiozaki/perturb/issues/83) in `29cf847`, [#106](https://github.com/yoichiozaki/perturb/issues/106) in `a8109ba`, slices A and B of [#84](https://github.com/yoichiozaki/perturb/issues/84) in `46e2b20`, its slice C in `a08b525`, its slice D and the CI repairs in `7343f9a`, its slice E1 in `97b78f3`, its slice E2 in `0048173`, its slice F in `ac4517a`, [#105](https://github.com/yoichiozaki/perturb/issues/105) in `4a3e972`, and parts C and D of [#93](https://github.com/yoichiozaki/perturb/issues/93) in the two commits that add their sections above.

Waiting on CI before the issues close:
- #46 and #47: push run [52507703430](https://github.com/yoichiozaki/perturb/actions/runs/52507703430) passed every job that ran. Its macOS jobs were cancelled because no hosted runner was acquired, and the rerun was cancelled by the next push without starting a job, so the next green push run, which holds their code, closes both.
- #49 and #50: push run [52515891574](https://github.com/yoichiozaki/perturb/actions/runs/52515891574) of `ec6091a` failed `conformance/compare.py` on every system. `verify_facts` still asserted that `experiments/stock/hold.json` with the fixed agent is incomplete; with #50 it passes (45 passed, 10 ineffective). The assertion now expects `passed`, `ineffective` candidates and `verify-search` exit 0, and `verify_facts` passed alone. #50 was reopened until a push run passes. Every other job of that run passed, and its Website run passed.
- #53: close it when a push run that holds `93b339e` passes. Run 52523242117 holds it; its `mutations-dotnet` shards failed for the missing scratch files above, fixed with #51.
- #48, #56 and the TypeScript first waves: push run [52545342985](https://github.com/yoichiozaki/perturb/actions/runs/52545342985) of `04dbc7b` failed `adapter-tests` on the stale Wave3 expectation and the Python and TypeScript mutation gates on three stale controls, all fixed with #55. Its C# mutation shards and `compare` passed on Windows and Linux; two macOS groups were cancelled.

- #55, #56 and #48: push runs of `fd438d7` and `f7a90b7` were cancelled by the next push; run [52560100460](https://github.com/yoichiozaki/perturb/actions/runs/52560100460) of `c734503` holds them.
- #57 and #58: push run [52563343894](https://github.com/yoichiozaki/perturb/actions/runs/52563343894) of `057560e` failed `compare` on Linux and macOS at the stale `truncate` expectation, fixed with #59; run 52573303103 of `66f485d` waits behind it, so the next green push run closes them.
- #59 and #61: push run [52589324323](https://github.com/yoichiozaki/perturb/actions/runs/52589324323) of `3383737` failed the TypeScript and C# mutation gates on three stale controls of #58's command-line code, and the macOS C# mutation shard on the unresolved scratch path; both fixed in `1c8eadd`.
- #62, #63 and earlier: push run [52604654226](https://github.com/yoichiozaki/perturb/actions/runs/52604654226) of `a7bf7a3` failed four mutation gates and one install, all fixed in the CI repair after #66:
  - The Python and C# controls that remove "A candidate's exposures must be the ones its arms show" survived. Since #62 a candidate that passed every trial, the only kind the search extends, was exposed in every trial with every fault applied, and the replay refuses an arm that shows otherwise (24 forged exposures of the deep search, each refused with the rule removed). The mutant is equivalent, so both controls are gone; the rule stays.
  - Four TypeScript controls named text that #58 and #62 had rewritten or moved to `model.ts`; each retargeted mutant fails the TypeScript suite.
  - Windows `adapter-tests` found no `sse-starlette==4.0.1`, which PyPI serves as a universal wheel; the next run decides whether it was transient.
- #65, #66 and the CI repair: push run [52614645309](https://github.com/yoichiozaki/perturb/actions/runs/52614645309) of `b9b0f3a` failed both TypeScript mutation shards, both fixed with #67:
  - The TypeScript control that drops the exposed count of an extended candidate's arms survived. It is equivalent, as the Python and C# ones were: 252 consistent forgeries of three deep searches (exposed, applied, passed and missed) were refused with and without it. It is gone.
  - The control that drops every `--` of a run no longer compiled: since #58 a run holds `[index, text]` pairs. It now reads the pair, builds, and fails `cli.test.ts`. A compile check of all 634 TypeScript mutants (`tsc --noEmit` on each, in a scratch copy) found no other.
  - Windows `adapter-tests` passed, so the missing `sse-starlette` wheel was transient.

- #67 and earlier: push run [52625226234](https://github.com/yoichiozaki/perturb/actions/runs/52625226234) of `3eac927` passed every job that ran; two macOS jobs were cancelled for want of a runner. The runs of `a356814` and `98d0732` were cancelled or still queued. A merge by the auto-merge bot starts no push run, so the next push tests `dd36914` (#92) too.
- #68 and #61: push run [52668793277](https://github.com/yoichiozaki/perturb/actions/runs/52668793277) of `01f7f37` passed the C# baseline that `PrivacyTests` had failed, and then every C# mutation shard stopped at the first stale control: #69 had moved the probe of a write that threw (#51) from `McpWireHandler.cs` and `A2AWireHandler.cs` into `Wire.cs`, but its four controls still named the handlers. They are now two controls on `Wire.cs`. A scan of all 1,338 Python, C# and TypeScript core controls found no other target that does not occur exactly once, after retargeting four controls on the derived-file lists that the search reports changed.
- The delegated #60: the run of pull request #98 failed one C# mutation baseline on Linux, in `CancellationTests` case "a cancelled deferral that holds a fail": `Not Exercised` where `Infrastructure Error` was expected. The pull request changes only Python. The case's request bound, 50 ms of real time, starts before the port records the call, so on a loaded runner it could expire before the deferral held `x`, whose faults then never applied. Every case of [`conformance/cancellation.json`](../conformance/cancellation.json) now bounds its request at 300 ms, and `y`'s delay is 2,000 ms, so the bound still ends long before the deferral would release `x`. The three suites read the vector, so no code changed, and the latch's mutation controls are unchanged. Pull request #98 was updated with main to run again.
- `98e124a` and everything before it: push run [52685753933](https://github.com/yoichiozaki/perturb/actions/runs/52685753933) passed all 40 jobs, macOS included, so #46 to #59, #61 to #71 and #92 can close. The run of `cff6a2b` failed one macOS baseline, `mutations-dotnet-1-2-typescript-1`, and pull request #98's run failed the Linux `mutations-dotnet-3` baseline, both on the same deferral case at 300 ms. A gather hands each member its turn through a `TaskCompletionSource` that runs continuations asynchronously, so in .NET the held call and the other member record their calls only when a thread-pool thread is free, while the request bound runs in real time; a pool starved at the start of a parallel baseline delayed that past 300 ms. The deferral case now bounds its request at 1,000 ms and its other member waits 3,000 ms, as the other real-time deadlines in the suites give 1,000 ms, and `CancellationTests` raises the thread-pool minimum to 64 so threads start at once. The other cases keep 300 ms: they hand no turn to another member.
- #72 to #83, #91 and #106: push run [52864140335](https://github.com/yoichiozaki/perturb/actions/runs/52864140335) of `46e2b20` failed the seven places that the section on CI repairs above lists; the next green push run that holds those repairs closes them, with #60 from pull request #98.
- The Website run [52877867660](https://github.com/yoichiozaki/perturb/actions/runs/52877867660) of `7343f9a` failed: Hugo, run with `--panicOnWarning`, refused the bare placeholder `<folder>` in this document as raw HTML. It is now a code span; a local `hugo --panicOnWarning` failed on the old text and builds the site with the new one, and `site/check.py` verified the output. The quick gate checks only paragraph lengths, so documents need that local build before a push.
- Push run [52891641953](https://github.com/yoichiozaki/perturb/actions/runs/52891641953) of `ac4517a` failed two gates on Linux and Windows, both in tests rather than in the code they test:
  - `mutations-dotnet-2`: the control on `Port.cs` that never finishes a member of a tool-call gather (#83) hung `ParallelTests.TheCallsOfOneAnswerRunAsAGather`, because every run of `conformance/parallel.json` waits for the gather. On Linux the runner's 120 s limit raised `TimeoutExpired`, which the gate reports as an error; on Windows the killed `dotnet test` left its test host holding the pipes, and the job ran into its 45 minutes. Each run in `ParallelTests` is now bounded: 30 s, and half a second once one run has missed its bound, so the class fails in seconds. Locally the mutant now fails 15 tests in 39 s with exit 1, and the unmutated oracle selection passes 1,662 tests.
  - `adapter-mutations`: `ACutDisposedAfterItsDeadlineReportsNothing` (slice E1, `97b78f3`) timed out in the baseline. Its arm's deadline of 100 ms is real time, and on a loaded runner it passed before the cut response arrived, so the treatment never held a body and the disposal the test waits for never happened. An arm whose deadline passes before the response is now not counted and another runs, up to 50, until ten arms have held the body at their deadline; the deadline is 200 ms, and the class raises the thread-pool floor to 64 as `CancellationTests` does. Each of the ten counted arms makes the same assertions as before. The control that drops the cancellation check from `Trial.TryExpose` fails the test in two runs of two.
- Push run [52907256641](https://github.com/yoichiozaki/perturb/actions/runs/52907256641) of `a3e6659` failed that test again on every system, in the plain adapter tests on macOS too. Two causes remained. `Task.WaitAsync` with a timeout throws rather than returning false, and the `Runner` ends a run at an aborted control and counts the time it takes to create the client, so on a slow runner the first control passed its deadline and no treatment ran at all. The treatment now marks that it holds the body: an attempt that never held one is skipped at once (`19d7af1`), and the deadline is 500 ms (`d32d27e`). Push run [52924304365](https://github.com/yoichiozaki/perturb/actions/runs/52924304365) of `63b58e3` still timed out on Linux, and the cause was in the test: the treatment awaited a delay on the arm's token after registering the disposal. A token runs its callbacks newest first, so the delay's callback resumed the arm, which left the `using` scope and removed the disposal's registration before it ran. The arm now awaits the disposal itself, and the callback records any exception of `Dispose`, which the test requires to be none. Pinned to one core, the old test timed out in three runs of three and the new one passed three of three; the `Trial.TryExpose` control still fails it.
- In push run [52939641127](https://github.com/yoichiozaki/perturb/actions/runs/52939641127) of `79b973d` the test passed on every system, but on Windows the control that drops the cancellation check in `Trial.TryExpose` survived all ten arms. At the deadline the timer cancels the arm's token, whose callbacks, the disposal among them, run on the thread pool, and then resumes the runner, which ends the arm. When the runner comes first, as it mostly does on a free runner, `completed` alone drops the report, so the mutant behaves as the code does. No test can open that window without a hook in the engine, and both orders record `unknown`, so the control is removed rather than kept as a coin toss; the check stays for the window, and the control that drops `completed` remains.
- `4a3e972` (#105) moved the text of two mutation controls, so pull request #104's run stopped at their occurrence assertion: Prettier wrapped the TypeScript MCP fetch's `carrying` call over two lines, and the Python MCP transport gained a second lost-session check for the late copy. The controls now name the wrapped text (`038af9b`) and the request path's check with its comment (`a3e6659`); run by hand, the first mutant fails five tests of `mcp.test.js` and the second eight adapter tests. A scan of every (file, old, new) control and of the 169 adapter controls finds no other target that does not occur exactly once.
- The same run showed the mutation jobs at their limits: Windows `mutations-dotnet-3` took 44.2 of its 45 minutes and `mutations-typescript-1` 42.1, and the macOS groups of two C# shards and a TypeScript shard were cancelled at 90 minutes (C# shards 36 to 44 minutes each, TypeScript 31). The macOS jobs took about 378 minutes together, more than four groups of 90 can hold. The C# controls now run in six jobs and the TypeScript controls in four; the four macOS groups are `adapter-hosts-tests-dotnet-6-python-2-4-checks`, `mutations-dotnet-1-3-typescript-1-3`, `mutations-dotnet-2-4-typescript-2-4` and `adapter-mutations-dotnet-5-python-1-3-compare`, about 84 to 101 minutes each by those times, and a macOS job has 135 minutes. No control is dropped; `scripts/workflows.py` passes with the 20 jobs and 4 groups, and the saved receipt that checks an old full run against today's plan names the renamed group.
- Releases 1.19.0 (`edbd3d3`) and 1.20.0 (`18dfe27`) are version commits made while the hosted gate was red: the push run of `edbd3d3` (52778004715) was cancelled and that of `18dfe27` (52801829138) failed, and the last push run that passed every job is [52685753933](https://github.com/yoichiozaki/perturb/actions/runs/52685753933) of `98e124a`. Neither was tagged or published. From now on a version commit names the push run that passed every gate on the code it releases, and comes after it.

Remaining, in this order: milestones 1.17 to 1.20 are complete and the version was 1.20.0 until #96 made it 2.0.0-rc.1 (the change log's 1.19.0 also holds #76, #79 and #92 of milestone 1.20, which were done first); #80 is done with its wire adapters in #105, #81 is done for gather members, #82 with redelivery and same-site placement and #83 for Agent Framework and Microsoft.Extensions.AI, and #106 in engines and readers, and #84 has its model faults (slices A and B), its MCP kind and paging (slice C), its A2A kinds (slice D), the exposure of an unread cut (slice E1) and of an unchanged replacement (slice E2), and its reference-host exit tests (slice F); then #85, #86 and #88 to #96 (milestones 1.21 to 1.24). The coding agent ended #79 and #87 without a change (pull requests #102 and #103, closed): #79 is done here in milestone order, and #87 went back to the coding agent with its two open rules decided (a finding moved if some longest common subsequence maps its call; a call at the same position persists rather than moves, so the issue's second exit case is one persisting and one new finding, exit 1), to be recorded in ADR 0059. `.github/copilot-instructions.md` now requires the coding agent to change code rather than end with a plan or a question. Each still needs the three runtimes, shared vectors where a record or command line shows the behavior, and a green hosted CI.

The coding agent has #85 part A (pull request #107), #86 (#108), #90 (#109), #89 slice 1 (#110) and #88 (#111), each assigned with its open points decided and its ADR number (0074 to 0078), and no edits to the change log or this document: their pull requests carry that text. A pull request that delivered only part of its issue was sent back with the missing points, and its description says `Refs`; the issue is reopened if the merge closes it.

Next: #85.

## Qualification speed

Problem: one CI job per system ran every gate in sequence. On the last run before this change (commit `9f3b14d`), the Windows job took 68 minutes, Linux 49 and macOS 54. On Windows the mutation gate took 1,975 s, the adapters gate 1,369 s (136 runs of it the adapters' mutation controls, one after another), `compare.py` 361 s and the oracle sweep 124 s. Within the mutation gate the Python and C# halves already ran side by side, but each ran its mutations one at a time, and the C# half (182 mutations at about 11 s each) was the long pole.

Decision:
- `scripts/qualify.py --job NAME` runs one of ten jobs: `checks`, `compare`, `mutations-python`, `mutations-dotnet-1` to `-4`, `adapter-hosts`, `adapter-tests` and `adapter-mutations`. Each runs the setup gates, builds what its own gates need and runs them. Without `--job` the script runs every gate in the old order. `scripts/workflows.py` requires `ci.yml`'s matrix to list exactly these jobs and the jobs to run every gate of a full run, the split gates in all their parts and shards.
- The mutation gates run each case on one of `PERTURB_JOBS` workers (default 1), each with its own scratch tree that must pass unchanged before it takes a case. `--shard K/N` runs every Nth case from the Kth. A Python mutation first runs its tests with `-x` and runs them again in full unless that run already shows the required failure, so the verdict is the full run's.
- `conformance/adapters.py --part hosts|tests|mutations` splits the adapters gate: the framework hosts, the adapters' own tests with the reference application, and the mutation controls, whose Python and C# halves run side by side. The oracle sweep's two suites run side by side too.
- CI caches pip and NuGet downloads. Pip still checks every hash, NuGet every lock file.

Measured locally: one Python mutation run takes 11 s in full; `--part python --shard 1/40 --jobs 2` (3 mutations, 2 workers, `-x`) took 20 s with both baselines, and `--part dotnet --shard 1/60 --jobs 2` (4 mutations, 2 workers) 22 s. The sweep spends 17 s generating its 10,000 cases.

Measured in CI, first design (six jobs, two C# shards, [run 52226445800](https://github.com/yoichiozaki/perturb/actions/runs/52226445800) on #45), Windows and Linux:

| Job | Windows | Linux |
| --- | --- | --- |
| checks | 12.6 min | 9.0 min |
| mutations-python | 3.9 min | 4.9 min |
| mutations-dotnet-1 | 11.8 min | 10.8 min |
| mutations-dotnet-2 | 15.5 min | 10.6 min |
| adapters | 17.6 min | 15.6 min |
| adapter-mutations | 7.8 min | 7.0 min |

The Python mutations took 269 s on Linux with four workers. Two C# workers on a four-core runner barely helped: 91 mutations took 880 s on Windows, 9.7 s each against about 11 s one at a time before. More shards scale; more workers do not. In the adapters job, the framework hosts' runs took about 10.5 minutes on both systems: hundreds of short host processes, bound by the CPU. Their comparisons need every host's record in one place, so the second design moves the rest of that job (about 3.5 minutes of SDK tests and the reference application) to `adapter-tests` and splits the C# mutations four ways. Both Python mutation jobs failed only after their gates passed: the NuGet cache's post step could not save a folder that a job without .NET never created, so that job no longer caches NuGet.

Measured in CI, second design (nine jobs, [run 52229425023](https://github.com/yoichiozaki/perturb/actions/runs/52229425023)): every job that passed took at most 10.4 minutes on Windows and 9.8 on Linux. `adapter-hosts` took 10.0 and 9.8 minutes, `adapter-mutations` 10.4 and 7.9, `adapter-tests` 5.9 and 3.0, and the C# shards 7.2 to 8.9 and 4.5 to 7.9. `checks`, at 12.6 minutes on Windows in the first run (724 s of gates, 382 s of them `compare.py`), was now the long pole, so a tenth job, `compare`, builds the Release CLI and runs `compare.py` alone. On both systems the account's twenty concurrent jobs were shared with another repository's run of eighteen, so most of this run's jobs waited in the queue; its wall time measures the queue, not the jobs.

Windows hang: in both runs of #45, `mutations-python` on Windows stopped after about 40 mutations, when a pytest run reached its 90 s timeout; Linux passed both times. The traceback named no mutation, and the mutations in flight finish in 4 s alone. Four workers confined to four efficiency cores of this machine reproduced it in two of three runs, and pytest's `faulthandler_timeout` showed the stuck test inside `asyncio.run`: `ProactorEventLoop._make_self_pipe` waited in `accept` in `socket._fallback_socketpair`. On Windows each event loop's self-pipe is a loopback TCP connection, and its closed port stays in TIME_WAIT for minutes. One run of the gate's test files makes 885 event loops in 9 s, and 2,000 loops left exactly 2,000 more connections in TIME_WAIT, so four workers used up the 16,384 dynamic ports within a minute. One worker at a time, as before the split, stayed below that. [`conformance/loopback.py`](../conformance/loopback.py), a pytest plugin that every Python mutation run loads, sets `SO_LINGER` to zero on both ends of each socket pair on Windows: 2,000 loops then left none in TIME_WAIT and took 1.0 s instead of 0.8. With it, `--part python --jobs 4` on the same four cores passed twice, 117 of 117 in 211 s. A mutation that fails or times out now names itself, and a timeout shows the stacks that the hanging test printed.

Flaky test: the Windows `checks` job of the second run failed `test_a_delay_advances_virtual_time_without_waiting`. A real 200 ms delay measured 187 ms, because asyncio runs a timer up to one clock resolution early and `time.monotonic` on Windows has a resolution of 15.6 ms. The test now allows that resolution, as the C# test allows 10 ms; a delay that did not wait still fails it.

Negative controls: a worker whose case survives stops the others and fails the gate; a run that stops at a failure other than the required one is repeated in full; `scripts/workflows.py` reports the missing gate when any one job, or every C# shard, is removed from `JOBS`.

Review: a code review found that the adapters job lacked a prerequisite. In a full run, the C# test gate builds the Release CLI that the proposal tests replay records with, so on a fresh runner the job would have failed every time. The job that runs those tests now restores and builds `Perturb.Cli` itself. The review also found that the coverage check passed with no C# shard at all; it now requires at least one. `scripts/workflows.py` checks only which job runs a gate, not that the job has the gate's prerequisites: only a run of `--job NAME` in a fresh clone, as on a CI runner, shows that.

CI after the change: [run 52236424569](https://github.com/yoichiozaki/perturb/actions/runs/52236424569) at `de736d3`, twenty jobs on Windows and Linux, all passed: 14.2 minutes from the push to the last job (06:04:17 to 06:18:31), against 68 minutes for the Windows job alone before. Windows `adapter-hosts` was the long pole at 14.0 minutes: 2.5 minutes of environments and type checks, then 10 minutes of host runs, against 7 in the run before, so a runner's speed moves it by minutes. The other jobs, Windows then Linux: `checks` 6.5 and 4.2 minutes, `compare` 6.7 and 4.9, `mutations-python` 5.0 and 5.2, the C# shards 7.1 to 9.4 and 4.7 to 8.6, `adapter-tests` 5.9 and 3.4, `adapter-mutations` 7.2 and 8.7, Linux `adapter-hosts` 10.2. A few jobs waited up to five minutes for a runner, and `qualified` twelve, behind other jobs of the account.

macOS: the first push to `main` with the split, `4345ac5` ([run 52240140793](https://github.com/yoichiozaki/perturb/actions/runs/52240140793)), passed every job that ran on Windows and Linux. Its macOS jobs waited for runners for up to 75 minutes, during a GitHub notice that macOS arm64 runners were short of capacity. GitHub cancelled four that it could not start ("The job was not acquired by Runner of type hosted even after multiple attempts"), then two, two, one, one and one on five reruns; one C# shard never started. Every macOS job that started passed. The shortage came before the split: the last push before it, `9f3b14d` ([run 52221634969](https://github.com/yoichiozaki/perturb/actions/runs/52221634969)), lost its one macOS job the same way. Ten macOS jobs need ten runners where one job needed one, so if the shortage lasts, run fewer and larger jobs on macOS, for example by letting `--job` repeat, and extend `scripts/workflows.py` to check the jobs of each system.

Next test: the framework hosts' and adapter mutations' jobs, at about ten minutes, set the wall time. To go below it, run the hosts' records in shards and compare them in one job, or start each host process once for several runs.

### Heavy gates leave the workstation

Problem: the full gate took 40 to 48 minutes on the shared i7-12700K workstation with every core busy. Earlier runs of it exhausted that machine's memory (see the `MemoryError` of slice D above), and the machine has crashed under such load. Contributors also had no way to run the hosted jobs on a commit without opening a pull request, and every documentation commit on `main` started all thirty jobs.

Decision:
- `scripts/qualify.py --quick` runs the light gates of `checks`: the setup gates, `scripts/workflows.py`, lint, formatting, type checks, both SDKs' unit tests, `conformance/fitness.py`, the reference interpreter's check and the live tables' check. It passed in 59 s on the workstation (pytest 18 s, `dotnet test` 12 s). It skips the oracle sweep, the soak and size checks, the benchmark builds, the packages and their installation, `compare.py`, the mutation gates and the framework hosts.
- `scripts/cloud.py` runs every job on the hosted CI for HEAD and follows it. It reuses HEAD's newest run or the run of the current branch's open pull request. Otherwise it pushes without forcing and starts a manual run on the current branch, or on `cloud/<commit>` from `main` or a detached HEAD. It prints each job as it finishes, the end of each failed job's log up to its `Gate failed` line, and exits 0 only when every job passed. Jobs that failed without running a step, as when no macOS runner took them, run again up to twice; a job that ran and failed never does. A manual run skips macOS unless `--macos`, and `ci.yml`'s new `macos` input carries that choice.
- A first CI job, `changes`, runs `scripts/scope.py`, which reads the changed files from GitHub's compare API: for a pull request from its base, for a push from the newest commit on `main` whose push run passed every job. The previous push is not enough: GitHub replaces a run waiting on `main` with the next push's, and a commit whose run failed must not pass behind a documentation commit. A change set of documentation only (`docs/`, Markdown files at the top level and in `.github/`) runs the `checks` job alone, because `checks` holds both gates that read documentation: `integrations/agents/table.py` and `conformance/install.py`. Such a change set also skips the core tests on Python 3.11 and 3.13. Package readmes and `spec/` are not documentation here. Any other change, a manual run, a push without a fully passed commit among the last 30 push runs, and a comparison that lists 300 files or fails run every job. `qualified` now also requires `changes` to pass. In the last 79 commits on `main`, 5 were documentation only.
- The matrix creates the longest jobs first (`adapter-hosts`, the C# shards, `adapter-mutations`, `compare`, `checks`, `adapter-tests`, `mutations-python`, by their Windows durations), with the job as the outer key. When the account's twenty concurrent jobs are taken, the long pole no longer waits behind short jobs.
- `conformance/adapters.py` prints how long the host runs took: the wall time, the ten slowest runs and each host's total.

Negative controls: `scripts/workflows.py` fails when `checks` stops running a gate that reads documentation, when a package readme counts as documentation, and when `ci.yml`'s matrix no longer takes its jobs from `scope.py`. Against GitHub, `scope.py` chose `checks` alone for a pull request of `dfb96cc` (one Markdown file) and every job for `de736d3` (eight files). It chose Windows and Linux for a pull request and for a manual run with `macos=false`. For a push after `dfb96cc` the last fully passed commit is `dfb96cc`; for a push of `dfb96cc` itself, whose own run is skipped, no earlier push run has the ten jobs, so every job runs on three systems.

Review: a code review found that the first design compared a push with the previous push (`github.event.before`). GitHub keeps one waiting run per concurrency group and cancels it when a newer one queues, so a code commit's waiting run could be replaced by a documentation commit's, which would then run `checks` alone and leave the code without its full run; a failed code commit followed by documentation would turn `main` green the same way. The push base is now the last commit that passed every job. The review also found that `cloud.py --new` could follow an older manual run when `gh` prints no run URL; it now waits for a run that did not exist before it started one.

CI after the change: `python scripts/cloud.py` on `5054fd3` pushed the branch, started [run 52286183341](https://github.com/yoichiozaki/perturb/actions/runs/52286183341) on Windows and Linux, printed each job as it finished and exited 0 when all 24 had passed. The run took 14.6 minutes from its start to its last job (11:32:44 to 11:47:22); `changes` took 0.1 minutes. Windows, then Linux: `adapter-hosts` 13.6 and 11.4 minutes, `adapter-mutations` 10.8 and 6.2, `compare` 8.7 and 4.8, the C# shards 4.9 to 7.3 and 6.3 to 8.5, `mutations-python` 7.1 and 4.7, `checks` 5.8 and 4.2, `adapter-tests` 4.9 and 3.0. Two Windows jobs waited 3.5 and 4.4 minutes for a runner. Run against the past runs, `cloud.py --run` reported 52269344062 as passed and printed, for 52229425023, the end of each failed job's log up to its `Gate failed` line: the mutation timeout's traceback and the flaky test's assertion.

Host timings: on both systems the 538 host runs took 568 and 569 s on 16 workers, 9,024 and 9,046 s added up. The ten slowest were all `model-outage` runs of .NET hosts, 52 to 58 s each, almost all of it SDK retry backoff. With about fifty such runs sorted first, all sixteen workers slept in backoff for roughly the first two minutes while the four cores idled. The Python hosts took about two thirds of the summed time, 17 to 23 s a run with four runs to a core, against 8.5 to 13 s for the .NET hosts. Decision: the outage runs get up to eight workers of their own beside twelve for the others, explorations first, so their backoff overlaps the CPU-bound runs; at most twenty host processes run at once instead of sixteen.

Second run: [run 52288790227](https://github.com/yoichiozaki/perturb/actions/runs/52288790227) on `63422df`, all 24 jobs passed in 13.8 minutes. On Linux the host runs took 466 s instead of 568 (8,070 s added up) and `adapter-hosts` 9.5 minutes instead of 11.4. On Windows they took 576 s on a slower runner: the runs added up to 9,825 s instead of 9,046, and the outage runs took 62 to 76 s, because the four cores stayed busy all the time. The pool on Windows is bound by the CPU, so only more cores or less work shortens it. Before the runs, Windows spent 136 s preparing. The .NET builds were done after 60 s, and the hosts waited for the agents' stack: its type check of `python/perturb` against the vendors ended after 116 s, and its host scripts' checks after 136 s. Decision: `--part tests`, which is not on the critical path, now builds every Python stack's environment and runs those type checks beside the adapters' tests, and `--part hosts` only builds the environments. A full run is unchanged: the environments, the type checks, then the hosts.

Third run: [run 52291398648](https://github.com/yoichiozaki/perturb/actions/runs/52291398648) on `f14393d`, all 24 jobs passed. `adapter-hosts` took 11.1 minutes on Windows (608 s in `adapters.py`: 112 s of environments, then 455 s of host runs, 8,058 s added up) and 8.0 on Linux (456 s, 413 of them host runs), against 13.3 to 13.6 and 11.4 at the start. Windows `adapter-tests` grew from about 5 minutes to 8.2 with the type checks. The run took 16.6 minutes because Windows `adapter-hosts` waited 5.4 minutes for a runner: another repository's run held six of the account's twenty concurrent jobs, so only fourteen started. The jobs are created longest first, but the waiting jobs do not get runners in that order. Windows `adapter-mutations` took 10.8 minutes. In the second run its C# halves had ended after 6.3 minutes and the Python adapter controls after 9.3, two of them at a time, so two cores idled for three minutes. Decision: that job runs three scratch trees per half.

Fourth run: [run 52294394618](https://github.com/yoichiozaki/perturb/actions/runs/52294394618) on `ce1415f`. Windows `adapter-mutations` took 6.3 minutes instead of 10.8, Linux `adapter-hosts` 6.6, and every other job 5.5 to 7.9 minutes, except Windows `adapter-hosts`: 13.4 minutes, 145 s of environments and 605 s of host runs (10,114 s added up) on a slow runner. Windows `mutations-dotnet-4` failed after 1.5 minutes: one worker's baseline on the unchanged tree did not pass, while the other worker had already rejected a mutant. The assertion printed no message, so the failing test is unknown. The only real-time bound in the oracle filter is `OutageTests.ADelayAdvancesVirtualTimeWithoutWaiting`, which required a real 200 ms delay to measure at least 190 ms; the Python twin failed the same way in the second design's run with 187 ms, because a timer can fire one clock interrupt early, 15.6 ms on Windows.

Decisions:
- The C# test, like its Python twin, now allows one Windows clock interrupt: at least 184 ms, and it prints the measured time. A delay that did not wait still fails it. The C# mutation baselines (`check_dotnet`, and the extension's controls in `check_chat_dotnet` and `check_http_dotnet`) now name each test that did not pass, with the first line of its message, from the TRX file.
- The host runs are bound by the four cores of a runner, so they now run on two: `adapter-hosts-1` and `-2` run `adapters.py --part hosts --shard K/2`, every second run of the sorted list. Each shard checks its own runs as before; the first also checks the phase refusals. A shard's last act writes `shard-K-of-2.json`, with the commit and its runs. A new job, `hosts (<os>)`, starts on each system once every `qualify` job has passed, downloads that system's two shard artifacts and runs `qualify.py --gather`: `adapters.py --part hosts --gather 2` requires both lists, this commit, every host run exactly once and the phase refusals once, then runs the unchanged cross-run checks over all 538 records. A full local run goes through the same loader. `qualified` requires `hosts` whenever the shards ran, and `scope.py` counts a push run on `main` as fully passed only with its `hosts` jobs.

Negative controls: over the Windows records of the fourth run, split into two shard lists, `--gather 2` passed in 0.8 s and rejected each of ten corruptions: a shard list missing, a run left out, a run listed twice, another commit, the phase refusals checked twice or never, one host's changed record, an MCP host's other tool list, a missing transcript and an exploration with a fault missing. `scripts/workflows.py` rejects a `ci.yml` without the `hosts` job, with it before the `qualify` jobs, without its `--gather` step, on one system only, reading other systems' shards, and a `qualified` job that does not require its result; it also rejects a missing host shard, a missing gathering gate and a gathering gate for three shards. `adapters.py` refuses `--shard` and `--gather` without `--part hosts`, together, `--gather 0` and `--shard 3/2`.

Fifth run: [run 52299195345](https://github.com/yoichiozaki/perturb/actions/runs/52299195345) on `b6c0054`, all 28 jobs passed. The shards took 5.5 and 8.4 minutes on Windows and 4.2 and 6.3 on Linux, against 13.4 and 6.6 for the one job before. Each `hosts` job took 0.5 to 0.6 minutes, 17 s of it `qualify.py --gather` and 1 s the checks themselves, and printed `agents: the 538 host runs of 2 shards checked together`. The shards were uneven: in the list's own order a host's Chat Completions and Responses runs alternate, so the first shard held every Chat Completions run and the second every Responses run, 3,354 against 5,029 s of host runs on Windows, and a Python host's Responses run took about 60 % longer than its Chat Completions run. With the per-run times of this run, grouping the runs by host and API before dealing them gives 4,711 and 4,734 s (143 and 160 Python runs before, 152 and 151 now). Decision: the shards deal the list grouped by host and API.

The run still took 17.0 minutes to its last `qualify` job, against 13.4 to 16.3 before, for want of runners, not for long jobs: its 28 jobs took 140.7 job-minutes, and the account's twenty concurrent jobs were shared. Windows `compare`, `mutations-python` and `adapter-mutations` started 3.6 to 4.3 minutes late, and `adapter-mutations` then took 10.5 minutes, against 6.3 in the fourth run on the same code, 577 s of it the mutation controls. The `hosts` jobs were created when the last `qualify` job ended, at 13:09:13, and started 92 and 101 s later: another repository's CI, macOS and Pages runs had started at 13:07:43. `qualified` started 6 s after `hosts`, as it did 6 to 8 s after its needs in the earlier runs. The wall time of a run is therefore bounded by its job-minutes over the runners it gets, about seven minutes for Windows and Linux on twenty runners, and by the slowest runner of the longest job.

Sixth run: [run 52302755652](https://github.com/yoichiozaki/perturb/actions/runs/52302755652) on `5261b8b`, all 28 jobs passed. The shards took 7.0 and 7.6 minutes on Windows and 5.0 and 5.0 on Linux. The longest job took 9.1 minutes (Windows `mutations-dotnet-4`), against 13.3 to 13.6 for Windows `adapter-hosts` before this work. The `hosts` jobs started 2 and 6 s after they were created and took 0.3 and 0.9 minutes. The run took 15.3 minutes, 147.7 job-minutes, because another repository's jobs held most runners when it started: eight jobs ran at first, and Windows `adapter-hosts-1` started 7.3 minutes late.

Push run on `main`: [run 52305585860](https://github.com/yoichiozaki/perturb/actions/runs/52305585860) on `1fa56c3` ran every job on three systems, because no earlier push run had passed the `hosts` jobs. Windows and Linux passed. GitHub did not give runners to three macOS jobs in the first attempt and three in the second ("The job was not acquired by Runner of type hosted even after multiple attempts", with a notice of macOS arm64 capacity constraints), and to one in the third; `cloud.py` started the first two reruns and `cloud.py --run` the third. In the fourth attempt macOS `mutations-dotnet-2` failed on its unchanged tree, and the new TRX diagnostic named the test: `OutageTests.StopAndDeadlineEndAnArmInsideAnOutage` found its control arm `Aborted`. Two causes fit, both of a busy machine. The 300 ms deadline is real time and also binds the control arm. And the treatment of the deadline run can end just after its third failure, which leaves the flag that the stopped run reads as its stop signal set before that run's control arm starts.

Decision: in both SDKs the test gives the deadline 1,000 ms, at most about 100 failures of 10 ms against the cap of 256 calls, clears the flag before the stopped run, and names the run and the issues when the control arm does not pass. The first local `qualify.py --quick` after that change failed the same way in `SemanticTests.RecoveryPreservesStopDeadlineAndCancellation`: its control arm was `Aborted` under a 100 ms deadline while both SDKs' tests ran. Two pairs of twins required a control arm to pass within 100 ms of real time: that one with `test_semantic_recovery_preserves_stop_deadline_and_cancellation`, and `EngineTests.DeadlineAbortsAHungArmAndClosesItForAbandonedWork` with `test_deadline_aborts_a_hung_arm_instead_of_passing`. They now give it 1,000 ms too; each Python test takes 1.0 s instead of 0.1. The other short deadlines in the tests assert only an aborted arm.

Next test: the push run of that fix on `main`, on three systems.

Push run of the fix: [run 52320157199](https://github.com/yoichiozaki/perturb/actions/runs/52320157199) on `0a55d94`. All 22 Windows and Linux jobs passed, `mutations-dotnet-2` included, and so did every macOS job that a runner took: 7 of 11 in three attempts. GitHub cancelled the other jobs after they had waited 15 to 35 minutes, 7 in the first attempt, 4 in the second and the same 4 in the third: `compare`, `checks`, `adapter-hosts-1` and `mutations-dotnet-2`. GitHub's status page listed no incident. GitHub runs at most five macOS jobs of a Free or Pro account at once, and another repository of the account had a macOS run from 15:03 to 15:55 UTC and another queued from 16:00. In this run and the previous one, the macOS jobs that ran took 3.9 to 9.5 minutes each, about 72 minutes for the eleven. With eleven macOS jobs a run, at least six always wait; some waited 26 minutes and then ran, others were cancelled. Splitting the gates into eleven jobs had made macOS that exposed.

Decision: macOS runs the same jobs as four groups (`qualify.py`'s `GROUPS`), each on one runner, one job after another, with each setup gate once: `adapter-hosts-tests-checks` (both host shards, then `--gather` over their records, `adapter-tests`, and `checks` last, so that the group keeps the packages that `checks` built, uploads them and prints their checksums), `mutations-dotnet-1-2`, `mutations-dotnet-3-4-python` and `adapter-mutations-compare`, the other jobs in the order of a full run. Four groups stay under the five-job limit and need no macOS `hosts` job; by the measured durations, less one setup per grouped job, each should take about 13 to 18 minutes. `scope.py` now emits the matrix as (system, job) entries, the groups first, and the systems of the `hosts` job, Windows and Linux. The scratch trees per job moved from `ci.yml` into `qualify.py` (`TREES`), so that a group's jobs keep theirs.

`scripts/workflows.py` requires the groups to hold every job once and, with their own gathering, to run every gate, and a full run's matrix to run every job once on every system, and a documentation change `checks` alone. It rejects a group missing a job, a job in two groups, host shards split over two groups (no gathering), a group named like a job, a group that runs `checks` before another job or whose name does not end with it, a `Package checksums` step for `checks` alone, a matrix that drops an entry, leaves macOS out or runs every job for documentation, the old job-by-system matrix in `ci.yml`, and a `hosts` job on every system. A code review found that the first order, `checks` first, cleaned `dist/` before the upload and lost the macOS packages and their checksums, which [releasing](releasing.md) relies on.

Next test: the push run of the groups on `main`, with all four macOS groups passing and `qualified` green, then a documentation commit, which must run `checks` alone on three systems and skip `hosts`.

Push run of the groups: [run 52337353169](https://github.com/yoichiozaki/perturb/actions/runs/52337353169) on `42e0184` ran 29 jobs instead of 36 and passed every one, `qualified` included. The macOS groups took 12.9 (`mutations-dotnet-1-2`), 13.5 (`adapter-mutations-compare`), 17.3 (`adapter-hosts-tests-checks`) and 16.8 minutes (`mutations-dotnet-3-4-python`). The first three got runners after 0, 5.4 and 8.2 minutes. The fourth waited 22.6 minutes while the other repository's macOS run held runners, and was cancelled; `cloud.py` ran it again, and it got a runner at once. `adapter-hosts-tests-checks` printed `agents: the 538 host runs of 2 shards checked together` 0.8 s after its second shard, and the checksums of the three NuGet packages and the wheel. The Windows and Linux jobs took 3.5 to 9.4 minutes. The first attempt ended 26.4 minutes after the push, and with the rerun the run took 44.7 minutes. Before the groups, the previous run's macOS jobs needed three attempts and four of them never ran.

Next test: this documentation commit, which must run `checks` alone on three systems, skip `hosts` and the other Python versions, and pass `qualified`.

Documentation commit: [run 52345570790](https://github.com/yoichiozaki/perturb/actions/runs/52345570790) on `a2ab60a`. `changes` printed `scope: 1 files changed since 42e0184d4b7f: ['checks'] on ['windows-latest', 'ubuntu-latest', 'macos-latest']`. `python-versions` and `hosts` were skipped. `checks` took 6.4 minutes on Windows and 4.1 on Linux. macOS `checks` was cancelled twice, after waiting 15.0 and 17.9 minutes, then got a runner in the third attempt and passed in 5.7 minutes, and `qualified` passed. Meanwhile the other repository ran one macOS job at a time, so the account's limit of five was not reached. GitHub's own arm64 capacity, which its annotation names, also holds macOS jobs back, whatever their number; `cloud.py` runs them again.

Next test: the next change's push run on three systems; on macOS, how often a group still waits past GitHub's cancellation.

TypeScript mutation time: [run 52530963147](https://github.com/yoichiozaki/perturb/actions/runs/52530963147) on `a7b1a1b` passed every Windows and Linux job, but the TypeScript mutation shards had become the longest jobs on every system: 34.5 and 31.8 minutes on Windows, 24.1 and 18.0 on Linux. On macOS, `mutations-dotnet-1-2-typescript-1` ran both C# shards in 10.5 minutes each and had rejected 272 of its 283 TypeScript mutations when `timeout-minutes: 45` cancelled it. The Windows log shows no hang (the longest gap between two rejections was 31 s). Each mutation took about 14 s, because 272 of the 583 mutations, those of the engine rather than an adapter, ran all 21 suites, and `cli.test.js` alone takes 7.9 s of one core: its 24 tests run the command line one after another. Decision: `check_typescript` runs a core mutation's likeliest suites first, by its file (for example `engine.ts`: engine, vectors, cancellation and outage), and the other suites only when those all pass. The first wave that fails decides, and it must be a caught failure; a mutation they miss still meets every suite, so the order costs time, never a verdict. A miss prints `TypeScript: its first suites missed a mutation of FILE`, so the order can follow the CI logs. Shard 1/40 locally rejected its 15 mutations in 67 s with scratch setup and baseline, and named one miss in `reader.ts` and one in `report.ts`, which the other suites caught.

Next test: the push run of that change, with each TypeScript shard well under its 32 minutes on Windows and every macOS group inside its time limit (45 minutes then, 90 since `d2c6d69`, below).

macOS time limit: since `704e49c` no push run of main has passed. The macOS groups took 20 to 36 minutes when they passed, and `mutations-dotnet-1-2-typescript-1` and `adapter-mutations-compare` were cancelled at `timeout-minutes: 45` in the runs of `3eac927`, `b9b0f3a` and `a7b1a1b`, on runners that GitHub reports as short of capacity. Decision (`d2c6d69`): the `qualify` job's limit is 90 minutes on macOS and stays 45 on Windows and Linux. `qualified` still requires every macOS job to pass, so no check is weaker; only a slow runner no longer ends a group that would pass.

Next test: the next push to main, with all four macOS groups passing inside 90 minutes.

Found by CI: push run [52652367967](https://github.com/yoichiozaki/perturb/actions/runs/52652367967) of `771a560` failed two mutation gates, neither from a wrong rule.
- **C# baseline.** Every C# mutation shard failed its baseline on all three systems before any control ran. `PrivacyTests` (#68, in the oracle filter) reads `conformance/manifest.json` and `conformance/markers.json`, but `check_dotnet` copied neither into its scratch tree. Its static initializer then threw, and every test of the class failed. The run of #68's own commit had been cancelled, so this is the first run that showed it. Both files are now in the resource list. A scan of the oracle classes found no other file they read that the list lacks.
- **Python control.** The control that drops committed checks from the parser's set of writes (#61) survived on Ubuntu and Windows. The only test that caught it was in `test_engine.py`, which the Python mutation run does not use, and it used `pytest.raises`, which the runner does not count. Since #71, the attempts vector and the `test_attempts.py` test that once caught it are refused earlier, by the registered-capability check. `test_a_committed_check_makes_its_operation_a_write_before_any_host_binds` now checks the rule in `test_attempts.py`, with a negative control that replaces the read beside the write. The C# twin had the same gap: `EngineTests`, which covers it, is outside the oracle filter. `AttemptTests.ACommittedCheckMakesItsOperationAWriteBeforeAnyHostBinds` closes it. Each mutant was checked by hand: Python failed with `AssertionError`, C# with one failed test. TypeScript core mutants run every suite, `engine.test.js` among them, so its twin was already caught.

Next test: the push run of this fix, with every mutation shard past its baseline and no surviving control.

### Python and TypeScript mutations in more jobs

Found by CI: the push runs of `07dc86e` and `c54dcb1` were cancelled at the 45-minute job limit in `mutations-python` (Linux, and both systems in the second) and in one or both `mutations-typescript` shards on Windows. Each Python control reruns the core's suite on one of four scratch trees: 404 controls took 41 minutes on Windows in the run of `18dfe27`, about 24 s each, and 757 TypeScript controls in two shards took up to 42. On macOS the group `mutations-dotnet-1-2-typescript-1` took 86 of its 90 minutes (C# shards 28 and 24, the TypeScript shard 32).

Decision: `mutations-python` is two jobs, `mutations-python-1` and `-2` (`mutations.py --part python --shard K/2`), and the TypeScript controls are three, `mutations-typescript-1` to `-3`. On macOS the four groups are `adapter-hosts-tests-python-2-checks`, `mutations-dotnet-1-3-typescript-1`, `mutations-dotnet-2-4-typescript-2` and `adapter-mutations-python-1-compare`; by the measured times the longest should take about 62 minutes. `scripts/workflows.py` now requires every Python shard as it requires every C# and TypeScript shard, and the saved receipt that checks an old full run against today's plan names the renamed jobs. No control is dropped or weakened.

Found by CI again: in push run [52846387870](https://github.com/yoichiozaki/perturb/actions/runs/52846387870) of `75af838`, every TypeScript shard passed (at most 37 minutes, on Windows), but at 513 Python controls Windows `mutations-python-2` was cancelled at 45 minutes and Windows `mutations-python-1` failed after 8 minutes: one control's rerun of the core's suite (`facts = bool(self.design.facts)`) passed the 90 s limit of a pytest run, with no stack printed, so no single test hung. On Linux the two shards took 36 and 23 minutes. The core's 33 test files now take 32 s alone on a workstation, against 9 s when the 90 s limit was set (#45), and a Windows runner runs four such trees side by side.

Decision: `mutations-python` is four jobs, `mutations-python-1` to `-4` (`--shard K/4`), and a pytest run of the Python mutation gate may take 300 s; a hanging test still prints its stacks after 60 s through `faulthandler_timeout`. On macOS `mutations-python-3` joins the group of `-1` (`adapter-mutations-python-1-3-compare`) and `-4` that of `-2` (`adapter-hosts-tests-python-2-4-checks`), so each group runs the same controls as before. `scripts/workflows.py` requires all four, and the saved receipt names the renamed jobs.

Next test: a push run in which every `mutations-python` and `mutations-typescript` shard and every macOS group ends inside its limit.

### Pull request runs cancelled, and flakes under load

Found on 2026-12-31: every `pull_request` run of the gate on a `copilot/` branch was cancelled within one to five minutes of starting or rerunning, each with the annotation "The run was canceled by @yoichiozaki". Push runs on `main` were never cancelled. The cancellations do not come from a workflow: `ci.yml` cancels only an older run of the same pull request, the auto-merge workflow cancels nothing, and `scope.py` only reads the API. Three bursts followed the start of a Copilot cloud agent session (17:22, 18:27 and 19:35 UTC), but later ones came with no session running. The actor is not known.

A run of the same workflow dispatched on the branch was not cancelled: `gh workflow run ci.yml --ref BRANCH -f macos=false` (`53030134702` and four more). The failed `qualified` of a cancelled pull request run on the same commit still blocks the merge, so a pull request whose dispatched run passed on its head is squash-merged as admin. #112 was the first, after run 53031390125.

Two flakes reddened `main` under that load, and each now names or avoids its cause:
- **TypeScript.** One TypeScript mutation baseline on Windows (run 52985777255) reported `# cancelled 1` after 77 s, so one test hung past `--test-timeout=60000`. The baseline's assertion printed only the last 4,000 bytes of the TAP report, which did not name the test. It now prints every `not ok` test with the lines that say why.
- **C#.** `ParallelTests.ACallCancelledWhileItsAnswerWaitsLeavesTheAnswer` (run 53025859136, Windows `mutations-dotnet-1` baseline) yielded before cancelling a call that waits for the rest of its answer. When the yield passed the port's 100 ms quiet period, the answer started with that call alone and the trial ended as Infrastructure Error. A 150 ms pause in place of the yield reproduces it. The test now cancels at once, since `MemberAsync` returns only when the call waits.

Next test: a push run on `main` in which both baselines pass, and the dispatched runs of the open pull requests.

### Mutations outgrow their jobs again

Found by CI: push run [53146645270](https://github.com/yoichiozaki/perturb/actions/runs/53146645270) of `d7679aa` cancelled 17 jobs at their limits.
- **Windows and Linux.** At 45 minutes, C# shards 1 and 6 ran out on Linux and 2, 3 and 6 on Windows. The first and third TypeScript shards did on Linux, and three of them on Windows. Three Python shards did on Windows.
- **macOS.** All four groups ran out at 135 minutes. A C# shard took 40 to 48 minutes, a TypeScript shard 48 and a Python shard 37 to 39, about 700 minutes in all.

In push run 53042335360 of `8b25f2c`, the last that passed, the Windows shards took 24 to 32 minutes (C#), 23 to 34 (TypeScript) and 17 to 28 (Python), and the macOS groups 91 to 102. Three things grew between the two runs:
- **The controls.** From 681 to 786 in C#, from about 1,000 to 1,364 in TypeScript and from 565 to 722 in Python.
- **The cost of each.** A C# control took about 20 s on Linux against 9, and a TypeScript control 7.6 s against 4.9. Each C# mutant rebuilds the core and runs every test that `ORACLE` selects, and the reference rules of #94 added their vectors to `ScriptTests` and `SearchOracleTests`.
- **A test file.** The Windows baseline of `mutations-typescript-4` failed `grouped.test.js` at the 60 s limit for a test file: its twelve grouped-call searches on three frameworks take 15 s on a workstation, and a runner runs two trees side by side.

Decision: the controls run in more jobs, and none is dropped or weakened.
- **Shards.** The C# controls run in ten jobs, the TypeScript ones in eight and the Python ones in eight.
- **macOS.** It runs five groups of 240 minutes (180 at first, below): `adapter-hosts-tests-dotnet-9-10-python-7-8-checks`, `mutations-dotnet-K-K+1-typescript-K-K+1-python-K-K+1` for K of 1, 3 and 5, and `adapter-mutations-dotnet-7-8-typescript-7-8-compare`. By the times above, each takes about 150 minutes. Five groups take every macOS runner the account has, and a sixth would wait for one.
- **The grouped searches.** They are split by framework into `grouped.test.ts`, `grouped-ai-sdk.test.ts` and `grouped-langgraph.test.ts`, which share `test/grouped.ts` and take 4 to 5 s each: the same 14 tests.

`scripts/workflows.py` passes with the 32 jobs and 5 groups, and the saved receipt that checks an old full run against today's plan names the renamed group and the last Python shard.

Open risk: every shard builds and checks a scratch tree for each group of controls, so more shards add that cost again. The C# filter grows with every vector the reference rules gain. Running fewer of its tests for a mutant would cut that cost, but that needs a way to pick the tests that still keeps the check that every mutant runs as many tests as the baseline.

Next test: a push run in which every shard ends inside 45 minutes and every macOS group inside its limit.

Found by CI: in push run [53176843220](https://github.com/yoichiozaki/perturb/actions/runs/53176843220) of `bf3142a`, Windows `mutations-typescript-4` stopped at a surviving control: `if (false)` in place of the rule that a `redeliver` fault needs `perturb.dev/v3`. The freeze had made the `v1` and `v1alpha1` cases of `invalid` in [`redeliver.json`](../conformance/redeliver.json) and [`late.json`](../conformance/late.json) set `sampling` to null. Their suites merged the changes into the base as they were. So each parser refused the null (`Expected non-null fields`), and the rule under test never ran. The other vector files say that a null value removes the field, and their suites do so. Both files now say so too, and their suites in Python, C# and TypeScript remove the field. With the old Python suites, both Python controls of the rules for `late` and `redeliver` survived, 108 tests passing; with the new ones each fails one test. Each TypeScript control fails `late.json` or `redeliver.json` after a clean build. Each C# control gives exit 1 with one Failed outcome of the 107 tests of `LateTests` and `RedeliverTests`. The vectors' other null changes, in `budgets`, `goals`, `outage`, `profiles`, `reconciled`, `sampling` and `unchanged`, already went through suites that remove the field.

The same run found two more things:
- **The adapters' C# baseline.** The C# half of `adapter-mutations` failed its baseline on both systems with `FileNotFoundException : conformance/corpus\v2\records\proposal-swap-fixed-remove-guard.json`. `AdapterTests.ProposalSdk` in Perturb.Extensions.AI.Tests reads the v2 records that the freeze moved into the corpus, and `_check_extensions` copied only the top-level vector files into its scratch tree. It now copies `conformance/corpus` too. Locally, the baseline of `check_http_dotnet` then passed and its first control was caught, in 52 s.
- **The queue.** After about 95 minutes the five macOS groups were still queued while Linux and Windows jobs ran, and `checks`, `compare` and `adapter-tests`, last in `JOBS`, had not started. `checks` and `compare` now come first: at 25 and 23 minutes on Windows they are as long as a mutation shard, and they read the most of what a change touches.

In push run [53184180925](https://github.com/yoichiozaki/perturb/actions/runs/53184180925) of `9aa25f7`, every Linux and Windows job passed:
- **Times.** The longest were the Windows TypeScript shards at 31 to 39 minutes. The C# shards took up to 34 and the Python shards up to 31.
- **The order.** `checks` and `compare` passed within the first half hour.
- **macOS.** Only one group found a runner at the start; the other four waited 75 minutes. The group with `checks` ran the host shards in 15 minutes, two C# shards in 61 and two Python shards in 43, as estimated.
- **`adapter-tests` on macOS.** It then failed `test_live_campaign_runs_only_declared_cells_offline`, which came with #111 after the last macOS run that reached the adapter tests. `live.py` builds the C# agent in a git worktree under a temporary folder. macOS reaches that folder through a link, so `dotnet` named the core's sources under `/private/var` and the agent project under `/var`, and the agent could not see any type of the core (`CS0234: The type or namespace name 'Adapters' does not exist in the namespace 'Perturb'`). `live.py` now resolves the folder, as `conformance/mutations.py` does for its scratch trees.

The other four macOS groups passed in 143, 149, 157 and 170 minutes, the last with 10 of its 180 to spare, so a macOS group now has 240 minutes, and GitHub allows 360. Push runs on `main` run one at a time (`concurrency` without `cancel-in-progress`), so the run of `a7add96` waited for this one.

Open risk: a Windows TypeScript shard has 6 minutes left of its 45.

Push run [53199657848](https://github.com/yoichiozaki/perturb/actions/runs/53199657848) of `a7add96` could not pass: its macOS group `adapter-mutations-dotnet-7-8-typescript-7-8-compare` found no runner ("The job was not acquired by Runner of type hosted even after multiple attempts"), so it was cancelled for the run of `5cfc705`. In push run [53214085019](https://github.com/yoichiozaki/perturb/actions/runs/53214085019) of `5cfc705`, the Windows baseline of `mutations-typescript-2` failed again at the 60 s limit for a test file, this time in `engine.test.js`: 3,742 tests passed and one was cancelled. Its test `a reader takes a record up to its version's limit` reads records of 96 and 128 MiB. It took 5.0 s on a workstation, most of it in `withinStructure`, which counts braces, brackets and commas before decoding: 0.9 to 1.6 s for each read of 96 MiB, because `count` went through the bytes with `for...of`. An index gives the same counts in about a quarter of the time, so the test now takes 1.9 s. `envelope.ts` counts the same way for `v2` files and now uses an index too. The mutation controls of those counts change the comparisons, which are unchanged.

### Mutation controls on Linux only

Problem: in push run [53184180925](https://github.com/yoichiozaki/perturb/actions/runs/53184180925) of `9aa25f7`, the last job ended 247 minutes after the push on macOS, 92 on Windows and 103 on Linux.
- **Where the work is.** The mutation controls took 615 of Linux's 668 job minutes, 772 of Windows's 854 and 621 of macOS's 743. The other five jobs took 53 minutes on Linux and 82 on Windows.
- **Why macOS is last.** A hosted macOS runner has three cores and 7 GB against four and 16 GB, and the account runs at most five macOS jobs at once, shared with its other repositories. Four of the five groups waited 75 to 81 minutes for a runner, with GitHub's notice that macOS arm64 runners were short, and each group ran its jobs one after another for 143 to 170 minutes.

Decision: only Linux runs the jobs of `qualify.py`'s `MUTATIONS`, the 26 mutation shards and `adapter-mutations`. Windows runs `checks`, `compare`, `adapter-tests` and the two host shards, and macOS runs the same jobs as two groups, `adapter-hosts-compare` (both shards, the gather, then `compare`) and `adapter-tests-checks`. A macOS group has 90 minutes. No control is dropped or weakened.
- **Why the controls need one system.** A control asks whether a test catches a wrong rule. Whether it does depends on the test and the rule, not on the system, and every control was caught on Linux, Windows and macOS in the last run that passed on all three. Every system still runs the three SDKs' tests, the sweeps, `compare.py`, the adapter tests and the agent hosts.
- **The checks.** `scripts/workflows.py` refuses a job of `MUTATIONS` that runs a gate other than a control or what prepares it (setup, the TypeScript install, the wheel), a matrix that runs such a job on another system or leaves one out, and groups that do not hold each other job once. With the filter removed from `scope.matrix`, it reports `windows-latest runs [... 'adapter-mutations', ...]`; with `compare` taken out of a group, it reports the group and `conformance/compare.py` as not run. The saved receipt that checks an old full run against today's plan names the new groups and a Windows shard that is no longer planned.

Expected: by the job minutes above, a full run needs about 850 job minutes instead of 2,265, and its last job should end about an hour after the push instead of four hours, when macOS runners are free.

Open risk: a system-specific bug that only a mutated core shows, not the tests, is no longer looked for on Windows or macOS. The tests themselves still run everywhere.

Next test: a push run of this change in which 39 qualify jobs pass, the two macOS groups inside 90 minutes, and the run ends within about 70 minutes of the push.

Push run [53223618748](https://github.com/yoichiozaki/perturb/actions/runs/53223618748) of `90e324b` passed all 49 jobs, and `qualified` passed 55.5 minutes after the push, against 247 before:
- **Job minutes.** 645 on Linux, 84 on Windows and 59 on macOS, 788 in all against 2,265.
- **Last job per system.** On Linux it ended after 54.7 minutes, on Windows after 39.1 and on macOS after 50.6, against 103, 92 and 247. The longest job took 32.5, 34.9 and 34.4 minutes.
- **macOS.** The groups got runners after 6.0 and 16.3 minutes. `adapter-hosts-compare` took 25.0 minutes and `adapter-tests-checks` 34.4.
- **The run before.** The run waited about three minutes for push run 53214085019 of `5cfc705`, which was cancelled. In that run, Windows `mutations-typescript-2` had failed its baseline when `engine.test.js` reached the 60 s limit for a test file, with the shard's scratch trees running side by side. Windows no longer runs the shards, and `checks` runs the same file there alone.

Open risk: most of the 55 minutes is now the Linux mutation shards queued behind the account's 20 concurrent jobs, and the longest took 32.5 of its 45 minutes.

### The release workflow (#41)

Problem: #41 asks for a release workflow with OIDC Trusted Publishing and provenance attestations, which only the owner runs and which publishes the digests that CI printed. There was none, so a first release meant uploading files by hand and comparing digests by eye.

Decision: [`release.yml`](../.github/workflows/release.yml) starts only by hand and publishes what a qualification run built, never a new build ([releasing](releasing.md#the-release-workflow)):
- **verify** reads the run's Linux `checks` artifact. [`scripts/release.py`](../scripts/release.py) accepts it only if the run is the commit's release receipt, the one that `cloud.py --receipt` gives. The artifact must hold exactly the five packages of the commit's versions, each with the SHA-256 of the run's "Package checksums" step. `reproducible.py` prints the `.nupkg` digests earlier in the same log, and those lines do not count. The job then attests the packages' provenance.
- **pypi**, **nuget** and **npm** run only if chosen and verify passed. Each waits in the environment of its name and signs in with Trusted Publishing, and no token is stored. A prerelease goes to npm's dist-tag `next`.
- **The checks.** `scripts/workflows.py` refuses a `release.yml` that starts other than by hand, has write access by default, reads a secret, or publishes from verify. It also refuses a registry's job without verify, its input or its environment, or one that publishes to another registry.
- **No rebuild.** The packages are the ones the run built. A rebuild on another day could use another .NET SDK patch and give other `.nupkg` bytes. `reproducible.py` already proved in the run that the commit packs to the same bytes.

What was tested, offline on Windows:
- **A real run.** The Linux `checks` artifact of push run [53229780412](https://github.com/yoichiozaki/perturb/actions/runs/53229780412) of `495b1b7` held the five packages with the digests that its log printed. In a worktree at `495b1b7`, `cloud.py --receipt --run 53229780412` gave the receipt: full, 49 of 49 jobs passed on three systems. `release.main` with that receipt wrote the packages into `pypi`, `nuget` and `npm` and `npm-tag=next`. With one digest changed, it refused the package.
- **The controls.** `release.cases()` refuses a changed byte, a missing package, another version's package, an extra file and a digest printed before or after the step. Five mutants of `release.py` each failed it: the digest comparison, the step's bounds, the extra-file check, the missing-file check and the dist-tag. The bounds mutant first survived, because the control printed the outside digest only before the step; it now prints it after the step too. `released_refused()` has seven faults. Without the environment, secret or `needs` check, `released()` accepts the matching fault and the gate says so.
- **The pins.** Each action is pinned to the commit of its latest release tag: `pypa/gh-action-pypi-publish` 1.14.3, `NuGet/login` 1.2.0 and `actions/attest-build-provenance` 4.2.2.

Not run: the workflow itself. Even with every input false, it would write public attestations. Nothing was published or reserved.

Remaining for #41: the owner's decision on the Python import name; the environments, Trusted Publishers and `NUGET_USER`; npm's first version by hand; and the first run of the workflow.

Next test: the owner's first run with every input false, whose verify job must accept the release commit's qualification run and attest five packages.

### C# controls stop at their first failed test

Problem: the open risk above. In push run [53229780412](https://github.com/yoichiozaki/perturb/actions/runs/53229780412) the ten C# shards took 19 to 32 minutes each, 262 of Linux's 686 job minutes, and the account runs 20 jobs at once. Each of the 812 core controls rebuilt the core and ran all 2,828 tests that `ORACLE` selects, about 40 s with two workers on a four-core runner. On a workstation the build took 4.1 s and the tests 12.2 s. The tests' own durations add up to 47.6 s, so a runner's few cores, not waiting, bound them.

Decision: a C# control first runs its filter with xUnit's `StopOnFail` (`-- xUnit.StopOnFail=true`), which the VSTest adapter has taken since 2.5.1; the repository uses 3.1.5. That run decides the control only with exit 1 and failed tests that each passed on the unchanged tree, by name. Any other end is run again in full and judged as before: survived, compile error, crash, missing tests or no tests. Python controls work the same way with `-x`. The same applies to `_check_extensions`: Microsoft.Extensions.AI, the HTTP adapter and the C# reference applications.
- **Why not pick tests per control.** Running the tests that caught a control last time would cut more, but it needs a map kept up to date, in the repository or in a CI cache. Stopping needs nothing, and a stale map is impossible.
- **What is given up.** A stopped run cannot count its tests, so a control that both fails a test and loses others is accepted when the failure comes first. A lost test alone still fails the gate, because it ends the stopped run without a failure, and the full run then counts.
- **xUnit's exit.** After the stop, xUnit 2.9's test host throws an unhandled `OperationCanceledException` in `XunitTestAssemblyRunner.RunTestCollectionAsync`. The failure is already in the TRX file, and `dotnet test` exits with 1. If the host ever died before recording it, the stopped run would show no failure and the full run would decide.

Measured on a workstation:
- **One control.** The control that drops `Time` from timed events: 212 of 2,828 tests fail in 11.4 s of tests; stopped, 150 ran, one failed, in 2.3 s.
- **All of them.** From the log of each shard of run 53229780412, the first test that the log names for each of 810 controls (two names did not match) ends at the quartiles 0.40, 1.26 and 3.24 s, on average 2.21 s, of a baseline that takes 9.02 s. 90 % end within 5.84 s.
- **Through the gate's worker.** With `check_dotnet`'s worker: the timed-events control and a statistics control were caught in 5.4 and 8.2 s instead of about 16; a control with extra parentheses was refused as `survived` after the full run, in 26.2 s; one that does not compile was refused as `compile error`. Reference application B's first control was caught in 2.4 s; one with extra parentheses was refused.

Expected: a C# shard in about half its time, or less. The shards are unchanged.

Next test: the push run of this change, in which every C# shard passes and takes less time than in run 53229780412.

## TypeScript engine

Slice 1 of the [TypeScript track](../ROADMAP.md#typescript--a-third-native-engine) adds a third native engine in `typescript/` ([ADR 0038](adr/0038-typescript-engine.md)): the model, the engine and the record reader for `v1alpha1`, `v1` and `v3alpha1` without facts, profiles, failure domains or timed events. Slice 2 adds its command line, and slice 3a its facts. It has no runtime dependency, and a feature of a later slice is refused, never ignored.

Decisions: the engine is held to the shared vectors, not to a reading of the other two: the reference interpreter's 117 cases and 70 forgeries and its sweep, the attempt, fault-pair, commit-binding, corpus, assurance and phase vectors, and the definitions of `sampling.json` and `relations.json`. `scripts/qualify.py` installs it from its lock file with `--ignore-scripts`, builds it and tests it in `checks` and `--quick`; `conformance/generate.py` runs its oracle suite beside the other two, so the 10,000-case sweep covers three engines; `conformance/fitness.py` checks its dependencies, lock file and import layers and adds its compiled declarations to `conformance/api.json`. CI sets up Node.js 22 for the jobs whose names end with `checks`, which `scripts/workflows.py` requires, and a `node-versions` job runs the suite on Node.js 24 and 26.

Measured on the workstation: 526 tests in 2.3 s; `qualify.py --quick` in 64 s; a 1,000-case sweep in 1.8 s. The negative controls, the findings and the commands are in the [TypeScript review log](reviews/typescript.md).

Found by CI: the first push run stalled the 10,000-case sweep on Node.js 22, because the engine created an `AsyncLocalStorage` per session and, before Node.js 24, each one slows every later asynchronous step. One module-level storage now maps sessions to their scopes; the sweep takes 17 s on Node.js 22.23.2, and `conformance/fitness.py` refuses a second storage. The push run of the fix, [run 52375877527](https://github.com/yoichiozaki/perturb/actions/runs/52375877527) on `106782f`, passed both `checks` jobs and every Windows and Ubuntu group; two macOS groups were cancelled because no runner acquired them ("The job was not acquired by Runner of type hosted even after multiple attempts"). Its second attempt passed one of them; `mutations-dotnet-1-2` on macOS was cancelled again for the same reason, so the run's conclusion is a failure of the `qualified` summary, with no failed test.

Slice 2 adds the `perturb` command line (`validate`, `run`, `replay`, `report`), the built-in targets that need no facts or domains, and a JSON and report writer that writes Python's bytes. On the six definitions at the top of `experiments/`, both variants, it writes the `run.json`, `stats.json`, `junit.xml` and `report.html` that the Python command line writes, line endings included, apart from the manifest, and prints the same summary, dry run and replay; the 7 runs of `sampling.json`, its 14 forgeries and the 35 attempt vectors agree too. `conformance/compare.py` now runs three command lines, replays each runtime's records on the other two and requires the Python and TypeScript files to be the same bytes apart from the manifest, and `conformance/mutations.py --part typescript` catches 18 wrong rules in 57 s; the CI's `compare` job runs both and sets up Node.js, which `scripts/workflows.py` requires. 576 TypeScript tests pass in 2.3 s. A code review found four divergences from the Python command line, all fixed, and one between Python and C# ([#46](https://github.com/yoichiozaki/perturb/issues/46)). Decisions, controls and commands are in the [TypeScript review log](reviews/typescript.md#slice-2-the-command-line-and-the-differential-gate).

Slice 3a adds facts: `session.observe`, the `facts` declarations, the `count` and `permits` checks and the `stock` target. Every vector of `conformance/facts.json` passes (115 more tests, 691 in 2.3 s); on the two `stock` definitions, both variants, the TypeScript command line writes Python's four files byte for byte apart from the manifest and prints the same summary, dry run and replay. `compare.py`'s facts check now runs its runs, replays, dry runs and 30 forgeries in three command lines (27 s locally), and 15 fact mutation controls join the 18 (33 caught in 58 s). Comparing the dry runs in three command lines found that the .NET dry run printed fact checks without their fields and a `committed` check without its operation; it is fixed, with a test and a negative control. Details are in the [TypeScript review log](reviews/typescript.md#slice-3a-facts).

Found by CI: push run 52383441352 (`204cb20`) failed the TypeScript mutation gate on Linux and macOS before any mutant ran. Each worker copies the package, and `shutil.copytree` followed npm's relative symlink `node_modules/.bin/tsc`, so the copied script could not find `../lib/tsc.js`; Windows uses `.cmd` shims, so the gate passed on the workstation. `06d9ca2` copies symlinks as symlinks and reports the build's stderr. The rest of that run's `compare` job passed in three command lines.

Slice 3b adds failure domains, `outage`, the virtual clock (`session.clock`) and the `reconcile` target. Every vector of `conformance/outage.json` passes (105 more tests, 796 in 2.7 s), and every forgery is refused with Python's message. On both definitions in `experiments/domains` and the 14 runs, the TypeScript command line writes Python's four files byte for byte apart from the manifest and prints the same dry run and replay; `compare.py`'s outage check runs in three command lines (50 s locally), and 23 outage mutation controls join the 33 (56 caught in 103 s). Two controls survived at first and each exposed a gap: a test now pins Python's record of a deferral that only a release followed, and the new run `after-last-mark` with forgery `trailing-outage-dropped` shows that a completed arm cannot end before the transitions it owes, which no vector or control in any runtime covered; a matching control was added in Python and C#. The .NET forgery test turned a removed list item into `null`, so it refused that forgery for the wrong reason; it now removes the item. A code review found that the engine checked domains, manifest entries and metrics in JavaScript's key order, which lists index-like keys such as `7` first, so it could refuse a different first entry from Python; the decoder now keeps the written order, with three tests and six controls (62 TypeScript controls). Details are in the [TypeScript review log](reviews/typescript.md#slice-3b-domains-outages-and-the-virtual-clock).

Open: pools, comparisons and explorations are compared between Python and C# alone.

Found by CI: push run [52394578105](https://github.com/yoichiozaki/perturb/actions/runs/52394578105) (`f2e2f1c`) failed every `mutations-dotnet` shard on its baseline, before any mutant: the gate expects 572 hand-counted oracle tests plus the vector-driven ones it computes, and the new outage run and forgery each added a theory row. `12027b6` counts them (574) and prints both numbers on a mismatch. `dotnet test --list-tests` cannot check the number: it shows the three rows of `A2AWireTests.ATaskFailedAfterCommitRecordsWhetherTheClientSawIt` as one test. The same run's Python, TypeScript, compare and checks jobs passed: the `compare` jobs on Ubuntu, Windows and macOS rejected 62 of 62 TypeScript mutants, the first full pass of that gate on Linux and macOS since `06d9ca2`, and ran the outage check in three command lines. macOS `adapter-hosts-tests-checks` was cancelled.

Slice 3c adds semantic profiles: the `profile` of a `v3alpha1` definition and its `attested` checks, the evaluators of the four profiles, `Tape`, and the `refund.v1`, `policy.v1` and `authority.v1` targets; the `v2` envelope is not ported. Every vector of `conformance/profiles.json` passes (130 more tests, 926 in 3.0 s). On its 5 runs and the 65 shared cases the TypeScript command line writes Python's four files byte for byte apart from the manifest and prints the same replay and dry run, and all 22 forgeries get Python's exit code, output and message (37 s locally, serially, without .NET); `verify_profiles` now runs its runs, replays, dry runs, the 65 cases and the forgeries in three command lines. Twenty-two profile controls join the 62 (84). Five survived at first: pairing a treatment with the first control when it runs, and removing any of four binding rules (policy evidence, authority plan, authority observation, authority ledger), which Python's suite let go too. A proposal host that proposes a different unit in each trial now pins the pairing, and four new forgeries in `profiles.json` each break one binding alone; all three readers refuse them, and five controls each in Python and C# (the four rules and refund availability) are caught, run on `test_profiles.py` and `ProfileTests` alone. The C# oracle count is 578. Details are in the [TypeScript review log](reviews/typescript.md#slice-3c-semantic-profiles).

Passed in CI: push run [52402085954](https://github.com/yoichiozaki/perturb/actions/runs/52402085954) (`bacd6db`, slice 3c) passed all 34 jobs on Ubuntu, Windows and macOS, including every `mutations-dotnet` shard with the corrected oracle count and the `compare` jobs with 84 TypeScript controls.

Slice 4a adds the adapter port and exploration: `Port` with the kinds an adapter offers at each call, `session.instrument`, `explore`, the boundary of a `v3alpha1` search, its reader and writer, and the `explore` and `verify-search` commands. Every exploration, port and boundary test of the other SDKs passes, with the shared `explore-varied.json` document and the 45 cases of `boundary.json` (87 more tests, 1,013 in 3.7 s). A serial Python and TypeScript comparison wrote 24 byte-identical explorations, cross-verified 22 documents with the same output and exit code and refused every forgery with the same message (37 s); every exploration of `compare.py` now runs in three command lines, each reader verifying another writer's search (boundaries 31 s, explorations 23 s, attempts 4 s, facts 28 s and outages 54 s locally, serially). Porting the reader found that Python's `verify-search` exited 1, a violation, with a `TypeError` on a forged evidence `trial` that is a list; both readers now require each evidence row's trial to be an integer before comparing them, and the forgery `evidence-trial-as-list` holds all three readers to exit 2.

Twenty-four exploration controls join the 84 (108). Eight survived at first. Five were gaps: no runtime tested that a kind offered through the port without a registered handler is dropped (now a test and a control in each), no forgery understated only an extended candidate's `exposed` count (now `extension-exposed-understated`, refused by all three readers), and four TypeScript tests now pin offers and commits that differ between arms and two values of one effect. Three are equivalent for every document a reader can see and are not in the gate: removing the check that each candidate is the next proposal (any reordering leaves the search a candidate short, so the reader still refuses it), comparing fault lists by length alone in that check, and counting every unfit placement as incompatible (with calls in one order, a two-fault set is proposed from one frontier only). The C# oracle count is 581. Details are in the [TypeScript review log](reviews/typescript.md#slice-4a-exploration-and-the-port).

Push run [52410477723](https://github.com/yoichiozaki/perturb/actions/runs/52410477723) (`44e4c45`, slice 4a) passed all 31 jobs, including the `compare` jobs on Ubuntu, Windows and macOS with 108 TypeScript controls; the three macOS jobs were cancelled while waiting for a runner, rerun and passed.

Slice 5a adds model faults over `fetch`: `perturb-agents/fetch`, the port of `FaultTransport` and `FaultHttpHandler` without the proposal swap. Through the OpenAI SDK for Node.js 7.80.0, a development dependency, every case of the four rewrite vector files is rewritten as the other two rewrite it, under v1 and v3alpha1. The SDK reads the four surfaces with its own errors and retries, and `explore-model.json` is written byte for byte (64 more tests, 1,077 in 3.7 s). The engine's one `AsyncLocalStorage` now also carries an adapter's request in flight, which its fault handlers read. The differential check, the defects it found and the controls are recorded in the review log:
- Python's rewrite against TypeScript's on 4 × 4,347 random mutations of the vector bodies.
- Python's transport let the `TypeError` of an object choice index escape, so an arm passed; C# rewrote that body.
- Both are fixed. `object-index`, `chat-legacy-call` and `responses-custom-call` now hold all three SDKs, in `truncate.json` and `content-filter.json`.
- Twenty-one TypeScript controls join the 108 (129), with six for the Python and C# fixes and the new cases.

The suite no longer waits for the SDK's retry backoff, so the fetch tests take 1.3 s instead of 15 s. `qualify.py --quick` passed in 95 s. Details are in the [TypeScript review log](reviews/typescript.md#slice-5a-model-faults-over-fetch).

Found by CI: push run [52417036838](https://github.com/yoichiozaki/perturb/actions/runs/52417036838) (`f29260c`, slice 5a) failed the `compare` jobs on Ubuntu, Windows and macOS. `compare.py` required exactly two rewrite cases per vector file to be refused, and `object-index` made three in `truncate.json` and `content-filter.json`. `d6abbe7` names the refused cases of each file instead, which is stricter than the count. The rest of that run passed; it was cancelled once it was superseded, since pushes to `main` queue behind each other.

Slice 5b adds MCP tool calls over Streamable HTTP: `perturb-agents/mcp`, the port of `perturb.adapters.mcp`, `McpWireHandler` and `McpTools`, with `operations`, `wireFetch` and `session_lost`. It passes the 48 cases of `mcp-wire.json` and the tool lists of `mcp-tools.json` (67 more tests, 1,144 in 3.8 s). In the exit test, a client of the official MCP TypeScript SDK 1.32.3, a development dependency, keeps a lost session, and its second refund and its `terminateSession` get 404 without reaching the server: the server refunds once. A body is decoded with `surrogateescape` and parsed by a port of Python's JSON scanner, and the endpoint follows Python 3.12.16's `urlsplit`. A differential check against Python's `_endpoint` and `_tool_call` on 16,000 random URLs and 16,000 random bodies found no difference; earlier seeds differed only on an IPvFuture literal outside ASCII, which httpx refuses. Of 60 mutation controls, 38 were caught at first and 6 were reworded. Fifteen were gaps that new tests now pin, such as the UTF-8 decoder's ranges, IPv4 part limits, trailing text and a write that does not commit. One test asserted inside its scenario without reading the arm's outcome. One control is equivalent, because the engine refuses nested operations. Fifty-nine join the 129 (188), and an adapter's controls now run its own suite. `qualify.py --quick` passed in 104 s. Details are in the [TypeScript review log](reviews/typescript.md#slice-5b-the-mcp-wire-adapter).

Found by CI: push run [52424542348](https://github.com/yoichiozaki/perturb/actions/runs/52424542348) (`9362f7c`, slice 5b) failed the `compare` jobs on Ubuntu, Windows and macOS before any TypeScript mutant ran. The gate copies the package for each worker and left out every folder named `dist`, which dropped the build of the official MCP SDK in `node_modules` as well as the package's own, so the copy did not compile. The OpenAI SDK has no such folder, and the workstation's mutation runs changed the package in place, so neither showed it. The gate now leaves out only the package's own `dist`; with the old rule forced back, a one-mutant run of `check_typescript` fails with the CI's errors, and with the new one it rejects both mutants in 16 s. Run [52420995877](https://github.com/yoichiozaki/perturb/actions/runs/52420995877) (`d6abbe7`) passed every job, the `compare` jobs on Ubuntu, Windows and macOS among them, which confirms the fix of the refused rewrite cases, except macOS `mutations-dotnet-3-4-python`, cancelled after 19.6 min.

That cancellation, macOS `adapter-hosts-tests-checks` in `9362f7c`'s run and macOS `mutations-dotnet-3-4-python` in `98e5d1c`'s run all carry the same annotation, "The job was not acquired by Runner of type hosted even after multiple attempts", beside GitHub's notice that macOS arm64 runners are short of capacity: no runner ever took the job, so it is neither a timeout (the limit is 45 minutes) nor a failure of the code. `scripts/cloud.py` runs such jobs again. Read the reason with `gh api repos/yoichiozaki/perturb/check-runs/<job id>/annotations`, since a job no runner took has no log.

Slice 5c adds A2A messages over JSON-RPC: `perturb-agents/a2a`, the port of `perturb.adapters.a2a` and `A2AWireHandler`, with `wireFetch`, `task_failed` and `task_failed_after_commit`. It passes the 59 cases of `a2a-wire.json` (85 more tests, 1,229 in 3.7 s). In the exit test, the A2A JavaScript SDK 1.3.0's own client, against its own server in process, reads a task that either kind failed as failed through `GetTask`, `CancelTask` and `SubscribeToTask`, as it reads the agent's own failed task, while the agent knows the task as completed or not at all. Its server keeps a failed task's status message in the history (2 messages where the adapter, answering as the Python SDK's server, gives 1) and words its errors otherwise with the same codes. The adapters import nothing from each other, so `a2a.ts` repeats the MCP adapter's endpoint, body reading and JSON reader, and its suite ports the MCP tables for them.

The reader records which values were written as floats, so `historyLength: 1.0` passes to the agent as in Python. A differential check against Python's `_endpoint`, `_message`, `_task_request` and `_remote` on the test tables and two seeds of random URLs and bodies found no difference. Of 120 mutation controls, 107 were caught at first, 8 were reworded because they did not compile, 3 were gaps that new tests now pin (a batch with only a protocol 0.3 message, a notification, `historyLength` on the other task methods) and 2 are equivalent. One hundred and eighteen join the 188 (306), 41 of them on the helpers repeated from the MCP adapter. Details are in the [TypeScript review log](reviews/typescript.md#slice-5c-the-a2a-wire-adapter).

CI: push run [52430536034](https://github.com/yoichiozaki/perturb/actions/runs/52430536034) (`98e5d1c`, slice 5c) passed every job. Its macOS `mutations-dotnet-3-4-python` job was cancelled after 16 minutes without a runner, as in the two runs before; `scripts/cloud.py` ran it again, and it passed in 22.8 minutes.

Slice 5d adds the `proposal.v1` swap to `perturb-agents/fetch`: `ProposalSwap`, `PROPOSAL_INTERVENTIONS` and `faultFetch(..., { proposal })`. With a fixture the adapter reads the request first, acts only as the one rule of the one model call and reads the answer as strictly as Python's `_fixture`: no member named twice, nesting at most 64, no unpaired surrogate, byte order mark, non-finite number or integer of more than 4,300 digits. It passes the 57 cases and 14 requests of `proposal-swap.json` (146 more tests, 1,375). In the exit test, the OpenAI SDK for Node.js reads both APIs, JSON and streamed, through a broken host that refunds the swapped subject and a fixed one whose guard refuses it.

- Porting found that Python and .NET disagreed: on a JSON answer, Python skipped a function whose name is a number or a boolean, while .NET threw and ended the arm as Infrastructure Error; a stream refused it in both. Python now refuses it, and `proposal-swap.json` gains `chat-json-name-number` and `responses-json-name-boolean`. With Python's fix reverted, exactly those two fail; .NET's 57 conformance rows pass unchanged.
- A differential check against Python's `_rewritten` and `_fixture` (seeds 1, 2, 3 and 7; 21,000 answers, 7,000 requests; seeds 7 and 11 again on the final code) found no difference. With two rules of the build broken it reported 211.
- One hundred and six TypeScript controls join the 306 (412). Six were gaps at first. Running the 16 rules first set aside as equivalent found three more gaps and one dead assignment, which was removed; without it, a JSON answer's large integer needed a test of its own.

`qualify.py --quick` passed in 105 s. Details are in the [TypeScript review log](reviews/typescript.md#slice-5d-the-proposal-swap).

Slice 6a adds `init`, `compare` and `pool` to the TypeScript engine: `pool`, `comparison`, `reportPool` and `report(after, dir, before)`, and the three commands. They check their inputs in Python's order and write Python's `pool.json`, `comparison.json` and report bytes; the paired φ denominator is an exact `BigInt` product and the McNemar p-value an exact tail rounded once to binary64, subnormals included. It passes a port of `test_statistics.py`, the pools and comparisons of `sampling.json` and profile runs that pool and compare (49 more tests, 1,424). `conformance/compare.py` now pools, bounds and compares in three command lines and requires Python's files and printed lines from TypeScript byte for byte; its pool, bound and tolerance checks passed locally, and the rest runs in CI.

- Porting found that the engine's `distinct` left out an event's virtual time, which Python and .NET compare. It now includes it.
- A differential check found one last-digit difference in 300 random unpaired Newcombe intervals. Python's `** 2` and .NET's `Math.Pow` call the Windows C runtime's `pow`, which is not correctly rounded for about 0.055% of the squares; the limits moved by up to 16 units in the last place, within the contract's 1e-12 but not the same bytes everywhere. All three SDKs now square by multiplying, the contract says so, and a test in each holds the two cases found; it fails in Python with `** 2` and in .NET with `Math.Pow`. After the fix, 13,000 random pools and comparisons and 7,449 McNemar pairs (207 subnormal) found no difference. Seed 1,007 joined the tests of all three SDKs, because a residue of 1,000 instead of 10,000 went unseen without it.
- Fifty-four TypeScript controls join the 412 (466). Ten of the first fifty were gaps at first, now pinned by tests: the worst of a violation and an incomplete run, Infrastructure Error as `stopped_early`, attrition on the before side and under the paired interval, the exact method with one uniform side, the before record in a report, and the command line's size and bound checks before reading.
- A code review of the slice found that `pool a -- b` pooled two records in Python and was refused in TypeScript. TypeScript now reads `--` as argparse does: Python 3.12 and 3.14 read 15 argument lists alike, and TypeScript exits as they do on each. Four more controls hold it.

`qualify.py --quick` passed in 97 s. Details are in the [TypeScript review log](reviews/typescript.md#slice-6a-init-compare-and-pool).

CI: push run [52439468750](https://github.com/yoichiozaki/perturb/actions/runs/52439468750) (`ce01fff`, slice 5d) passed every job that a runner took, the `compare` jobs with 412 TypeScript controls among them. Its macOS `adapter-hosts-tests-checks` was cancelled after 16.7 minutes with the annotation "The job was not acquired by Runner of type hosted even after multiple attempts"; a second attempt runs it again. On Windows, `compare` took 38.7 of its 45 minutes: 565 s for `compare.py` and 1,652 s for the TypeScript controls, about 4 s each. On macOS, the group `adapter-mutations-compare` took 35.7 minutes (414 s, 1,169 s and 491 s for the adapters' controls). Fifty more controls would have left Windows about three minutes of margin.

Decision: the TypeScript controls run as two jobs of their own, `mutations-typescript-1` and `-2` (`mutations.py --part typescript --shard K/2`), and `compare` runs `compare.py` alone. On macOS the shards join `mutations-dotnet-1-2-typescript-1` and `adapter-mutations-compare`, so there are still four groups, and a group installs the TypeScript packages once. By the measured times, the longest Windows job should drop from 38.7 to about 16 minutes and the longest macOS group from 35.7 to about 26. `scripts/workflows.py` now requires every TypeScript shard, as it requires every C# shard; with one shard or both dropped it reports `mutations.py` as not run, and before, it did not require the TypeScript part at all. Node.js is set up for jobs whose name contains `typescript` too, and those jobs save no NuGet cache, since they restore nothing.

Next test: slice 6b. `npm pack` builds a tarball that installs into an empty project without the network and runs `perturb init`, `run`, `compare` and `pool` there, without publishing.

Slice 6b makes the TypeScript package installable offline. The `checks` job packs it with `npm pack` after the NuGet packages, and `conformance/install.py` installs `perturb-agents-0.1.0.tgz` into an empty project with `npm install --offline --ignore-scripts`, an empty cache and a registry that answers nothing. There the installed `perturb` runs `init`, `validate`, `run` broken and fixed, `compare`, `explore` and `pool --before`, the four entry points import, and the README's example prints what the README shows. The tarball holds 40 files (187.9 kB): the build of `src`, the README and `typescript/LICENSE`, a copy of the root license that the test requires to be the same bytes. `pool --before` now runs for the wheel and the .NET tool too, and `install.py --runtime typescript` runs the npm part alone, in 1.9 s on the workstation. Its negative controls held: a runtime dependency failed the offline install with `ENOTCACHED`, a changed license byte and a changed README output each failed their checks. The package stays private and unpublished. Details are in the [TypeScript review log](reviews/typescript.md#slice-6b-the-npm-package).

Next test: the `semantic` commands and the `perturb.dev/v2` envelope in TypeScript. `conformance/compare.py` runs its semantic checks in three command lines with Python's bytes from TypeScript, and `install.py` stops skipping `semantic` for the npm package. Publishing waits for the owner to reserve the name.

CI: push run [52439468750](https://github.com/yoichiozaki/perturb/actions/runs/52439468750) (`ce01fff`) passed every job once its second attempt ran macOS `adapter-hosts-tests-checks` (19.4 minutes).

Found after the push of `f095536`: the Website workflow had failed for three pushes in a row (`98e5d1c`, `ce01fff` and `f095536`). Hugo 0.173.1 builds the site with `--panicOnWarning` and without raw HTML, and slice 5c's ADR text quoted the A2A JavaScript SDK's error as `"Task not cancelable: <id>"` outside a code span, so `<id>` was raw HTML. `scripts/cloud.py` followed only `ci.yml`, so none of the three reports showed it. The quotation is now a code span; the same Hugo release, checked against its published checksum, builds 80 pages on the workstation, and `site/check.py` verifies 78 pages, their links, source paths and search index. `cloud.py` now waits for the newest run of every other workflow for the commit and fails if one failed. On the runs of `ce01fff` and `9362f7c` it reports the failed and the passed Website build.

CI of `69e1cb0`: push run [52448421594](https://github.com/yoichiozaki/perturb/actions/runs/52448421594) passed the Website workflow and failed every .NET mutation shard on its baseline with `AssertionError: (878, 876)`. Slice 6a's two theory rows for the Newcombe squares were not in `conformance/mutations.py`'s hand-counted oracle tests; the count now includes them. Three macOS jobs were cancelled after 15 minutes without a runner assigned, so they ran no step.

Slice 7 ports the `perturb.dev/v2` semantic envelope and the `semantic` commands to TypeScript, so every command and record of the Python and .NET SDKs is now supported. `SemanticPlan`, `SemanticRun`, `runSemantic`, `SemanticSearch` and `exploreSemantic` follow Python's `semantics.py` and `semantic_search.py` rule for rule, and the commands print Python's lines and write its records, findings and report. `conformance/compare.py`'s semantic check now runs in the three command lines: the 65 shared cases, the rejections and the search, each record verified by both other readers and all three equal; it passed on the workstation in 124 s. `install.py` runs `semantic explore` and `verify-search` from the npm package too (2.1 s). The TypeScript suite has 1,445 tests. Fifty-one new mutation controls (517) are caught; two survivors showed that the command line's read limits were tested with whitespace after the document, and the tests now pad before it. Details are in the [TypeScript review log](reviews/typescript.md#slice-7-the-semantic-envelope).

Next test: a Node.js agent host in `integrations/agents` that runs the reference experiments through `perturb-agents/fetch` against the scripted model; the broken variant fails, the fixed one passes, and its records equal the Python and .NET hosts'. Publishing waits for the owner to reserve the name.

CI of `00e71e1`: push run [52453801196](https://github.com/yoichiozaki/perturb/actions/runs/52453801196) passed every job (38), and the Website workflow passed. The .NET mutation shards passed their baselines with the corrected oracle count. The three-way semantic check ran in the `compare` jobs (6.0 minutes on Ubuntu, 12.1 on Windows), and the 517 TypeScript controls in their shards (13.2 and 14.5 minutes on Ubuntu, up to 26.9 on Windows). No runner took macOS `adapter-mutations-compare` for 20 minutes, so GitHub cancelled it before any step; `cloud.py` reran it, and the second attempt passed in 23.3 minutes.

The documentation site now publishes `typescript/README.md` as its TypeScript engine page, linked from the sidebar, and Get started gains a TypeScript route that packs the package and installs it offline. Hugo 0.173.1 builds 81 pages, and `site/check.py` verifies 79 pages, their links and anchors, the source paths and the search index. On the workstation the route's commands ran: the broken refund exited 1, the fixed one 0, and `compare` wrote its report.

CI of `edd0046`: push run [52463987451](https://github.com/yoichiozaki/perturb/actions/runs/52463987451) passed every job (38) in 50 minutes, and Website run [52463987449](https://github.com/yoichiozaki/perturb/actions/runs/52463987449) published the TypeScript page.

### TypeScript tool definitions (#89, part)

Merged from pull request #110 as `43a3bf7` ([ADR 0077](adr/0077-typescript-tools.md)). The preview subpath `perturb-agents/tools` instruments a map of tool definitions through the native session. It accepts definitions whose `execute` is exposed and the tested LangChain `_call`, and it imports no SDK. It refuses what it cannot observe: an unregistered definition, a missing probe, an async generator or iterable result, and a constructed OpenAI Agents tool. The host instruments that tool's options before construction instead.

Qualified by run 53031377943, dispatched on the branch at `e478515`: all jobs passed on Windows and Linux. The branch lacked only main's CI fixes and #112, which merged without a conflict; the push run of main checks the merge.

Remaining for #89:
- constructed OpenAI Agents tools;
- detection of calls made outside the adapter;
- shared cross-runtime vectors;
- the scripted model, the Node.js host, the harness API and the TypeScript reference application.

### A TypeScript scripted model (#89, slice 2)

Decision ([ADR 0084](adr/0084-typescript-scripted-model.md)): the preview subpath `perturb-agents/scripted` exports `ScriptedModel`, a port of the Python and C# models. Its `fetch` answers Chat Completions and Responses requests offline from a script, and it imports neither an SDK nor the engine. No vectors had held the two existing models to each other. [`conformance/scripted-model.json`](../conformance/scripted-model.json) now holds six cases, written once from Python's model:
- a chat tool loop with two calls in one answer;
- a result whose call the history lacks, and a string that is not JSON;
- a Responses loop through `previous_response_id` that ends with `tool_choice: "none"`;
- messages in the Responses input;
- an unknown route (404);
- a refused step.

The Python, C# and TypeScript suites read every case, with the call arguments compared as JSON values because Python spaces them as `json.dumps` does. The three runtimes answered all six alike; no difference needed a decision.

Measured on the workstation:
- C# `ScriptedModelTests` pass 6 of 6. Their negative control changes one call id in the vectors to `call_7`, and then exactly that case fails.
- Python `test_adapters.py -k scripted_model` passes 7 tests.
- TypeScript `scripted.test.ts` passes 16, including the real OpenAI SDK, both models of the OpenAI Agents SDK and `faultFetch` over the model.
- `typescript_contract()` passes with three new negative controls: `scripted` importing `openai`, importing the engine, and `index` importing `scripted`.
- The README's example ran against the OpenAI SDK and printed `call_1 lookup {"order":"o-1"}` and `Order o-1 is shipped. 2`.

Remaining for #89:
- constructed OpenAI Agents tools;
- detection of calls made outside the adapter;
- the Node.js host, the harness API and the TypeScript reference application.

### A Node.js agent host (#89, slice 3)

Decision ([ADR 0085](adr/0085-a-nodejs-agent-host.md)): [`typescript/hosts/refund_openai_agents.ts`](../typescript/hosts/refund_openai_agents.ts) ports the Python OpenAI Agents host to the OpenAI Agents SDK for JavaScript (`@openai/agents` 0.25.0, `openai` 7.80.0) on the TypeScript engine. It keeps the same experiment files, tools, prompts, variants and model rule, and uses `instrumentTools`, `faultFetch` and the scripted model. The package build compiles it to `dist/hosts`, which the package does not ship. `conformance/adapters.py` runs it as `openai-agents/typescript` on both APIs: 28 framework, language and API hosts and 676 host runs, against 26 and 638. Each `adapter-hosts` shard sets up Node.js and builds the engine before the hosts run (`scripts/qualify.py` `split`, the `NODE` condition in `scripts/workflows.py` and `ci.yml`).

Measured on the workstation, by running the host and the Python reference hosts on the same definitions:
- Every reference experiment (ack-loss, model-outage, stale-status, filtered-prompt, repeated-call) in each of its variants, and the stop run, gave the Agent Framework host's record on both APIs.
- The malformed call reacted `refused`, with the record of the refusing hosts.
- The broken filtered reply was `raised` on both APIs, with the Python OpenAI Agents host's record; the fixed one gave the reference record. A probe of the caught errors showed `ModelRefusalError` on Chat Completions, `ModelBehaviorError` on Responses and `BadRequestError` for the filtered prompt, the classes of the Python SDK.
- No file of the runs holds a private text (the `unwritten` scan over 61 files).

The first exploration of `safety.json` was incomplete. `cut` on each model call ended its treatment as Infrastructure Error (`TypeError`), on both APIs and in both variants. The Node.js SDK reads a whole body after its retry loop, so a cut body reaches the agent as `fetch`'s `TypeError` (`fetch.test.ts` pins that). The host caught only `OpenAI.APIError` and `AgentsError`. It now also catches `TypeError`, as a Node.js application must for a lost connection. The four explorations then tried the same 47 faults as the reference and gave only `passed` and `violation`. The fixed host had no finding. The broken host found what the Python OpenAI Agents host finds on each API, plus `cut` on model #3: the failure comes after the refund, and the broken host runs the agent again. `unsafe()` adds that finding for the TypeScript host. It is the first finding that depends on the language of one vendor's SDK.

Remaining for #89 after this slice, besides the harness and the reference application, which [slices 4 and 5](#the-typescript-harness-and-reference-application-a-89-slices-4-and-5) add:
- constructed OpenAI Agents tools;
- detection of calls made outside the adapter;
- a live run of the host, and hosts on other JavaScript frameworks.

### A TypeScript recorded model (#89)

Decision ([ADR 0075, amendment](adr/0075-distilled-trials.md#amendment-the-typescript-recorded-model-89)): `perturb-agents/scripted` exports `RecordedModel(script, args, { arm })`, the TypeScript twin of Python's `RecordedModel` and C#'s `ScriptedModel.Recorded`. It gives each request the arm's next recorded turn: tool calls with the arguments `args` builds from each name, `""` for an empty turn before the last, `"Done."` for the last empty turn and after the script, and for a provider error a 503 with `retry-after: 0` and `retry-after-ms: 1`. It never reads a request body. The chat and Responses answer builders moved out of `ScriptedModel` into shared functions, and the scripted model's vectors still pass. `run` now takes `recorded` and refuses a script that the host did not bind, a different one, or a binding without a script (`The host must bind the definition's recorded script to an offline model`), as Python's `run(..., recorded=)` does; `explore` passes no binding, so no search replays a script. The command line's `run` and `explore` refuse a script with Python's message, `Built-in scenarios cannot run a recorded script`.

A retry takes the next turn, as in C#. Python also keeps answering 503 to a retry of the same model invocation, which only a host without `FaultTransport` sends. The TypeScript fetch has no invocation context, so the documents ask hosts to build the client on `faultFetch`, which records each SDK retry as its own model call. A test drives the real OpenAI SDK through `faultFetch` on both APIs: the statuses were 200, 503, 200, 200, and the treatment recorded three model calls and one `provider_error` note.

The Node.js host replays a definition with a script through `RecordedModel`, with `refundArguments` (order-1, and 3500 cents for `issue_refund`), and writes `"model": "recorded"`. It exits 2 with one line, before any arm and without an output folder, for a script in a search, a script whose model operation is not `model`, or a definition its registration refuses. Measured on the workstation, with the three hosts on the six offline cases of `distilled_trials`, on Chat Completions:
- outage trial 3, broken and fixed; the scripted ack-loss control (guarded); ack-loss recorded, guarded and fixed: the TypeScript records equal the Python and C# ones;
- the recorded ack-loss on Responses, guarded and fixed: equal to the Python host's;
- the divergent replay (`unknown_tool` on the model): the Python and C# hosts keep calling tools and end Inconclusive with `diverged` (exit 3). The OpenAI Agents SDK for JavaScript ends its run on the unknown tool, so the fixed host hands off before any refund, and the treatment fails its goal (exit 1, no refunds).

`distilled_trials` in `conformance/adapters.py` now runs the offline cases on the Node.js host too. It requires the other hosts' record in five cases, and in the divergent one exit 1 without a refund.

Fifteen TypeScript mutation controls were caught by hand, each failing one to three tests of `scripted.test.js` or the binding test of `distill.test.js`. They cover:
- the binding, the key-order-free comparison, and the refusals of the command line's `run` and `explore`;
- the recorded model's arm, abort, unknown route, unread body, 503, synthetic arguments, empty-turn rule and call numbering.

Four existing `scripted.ts` controls were reworded for the shared builders.

### The TypeScript harness and reference application A (#89, slices 4 and 5)

Decision ([ADR 0087](adr/0087-typescript-attach-harness.md)): `perturb-agents` exports `attach`, a port of Python's `perturb.harness` and C#'s `Harness`: rules, call budgets, cases, capability reports, `run`, `explore`, `reproduce`, and the same summaries and files. `wireModel` (`/fetch`) and `wireTools` (`/tools`) wire an agent on `faultFetch` and `instrumentTools`, and `runHost` in the new subpath `/host` is its command line. The grammar of the two command lines moved from `cli.ts` into `arguments.ts`. [`reference/support/typescript`](../reference/support/typescript) is the third copy of reference application A, a tool loop on the official OpenAI SDK that does not import Perturb.

The port includes what main gained while it was written: a `workload` that lets a saved search be resumed, parallel arms, and the refusal of a search whose factories share an object between arms ([ADR 0074](adr/0074-parallel-and-resumed-searches.md)), and the refusal of a handler that returns an unconsumed generator ([ADR 0076](adr/0076-synchronous-python-agents.md)).

The choices that the other two languages do not make:
- **Unwired tools.** Agent Framework's middleware and the .NET chat client see every tool call, so they can stop one that nobody registered. JavaScript has no such place: a framework calls the function it was given. `wireModel` therefore reads each model request, and one that offers an unregistered function, custom tool or function in a namespace ends the arm as Infrastructure Error before it is sent. `wiring.offer([{ name }])` states a tool that needs no fault.
- **Application A uses no agent framework.** The OpenAI Agents SDK refuses a garbled call before any tool code runs, where Agent Framework in Python and C# records a failed call of the tool, so its records could not equal theirs.
- **Discovery sends no request**, and refuses a definition that no arm could wire.
- **Any object can be an environment**, because JavaScript gives every object an identity. `null`, `undefined` and primitives are refused.

Measured on the workstation:
- The Node.js application prints `reference/support/expected/*.txt` byte for byte for the three policies and the follow-up run. Its 14 tests include the acceptance test of ADR 0074 on the naive and enforced policies: a search with eight arms at once, and one resumed from a cut of 20 candidates, write the bytes of the serial one. The three explorations took 18 seconds in one process, against 74 in Python and 11 in C#.
- The three languages write the same 35 files for the three searches (178, 197 and 197 candidates; 22, 4 and 0 findings), apart from the manifest and the `gather` flag of ten of Python's calls per search. `adapters.py` now requires it. One changed check id in a JUnit file or a record fails the comparison.
- The three command lines verify the nine searches and agree on 12 changes of policy. With the third writer, that part of the `adapter-tests` job takes 137 seconds.
- The harness suite has 128 tests and the host suite 50. The 32 shared cases of `host.json` pass in the three suites, and one now holds the whole capability report.
- Fifteen commands of the Python and the TypeScript host on the same shop (every command, both variants, a cut, a parallel search and three refusals) gave the same exit codes, the same 210 lines and the same 54 files, apart from the manifest.

What the port found:
- No shared rule id reached the limit of 48 characters, so a mutant that allowed 49 survived. `rule-ids.json` has two more cases, at 48 and at 49, which the three suites pass.
- No suite asserted the `agent_error` note of a handler that fails with `answers` off. The TypeScript one does now.
- The README of application A still gave the findings from before the model's new faults (17 and 3, now 22 and 4).
- `api.json` took a name from whichever module declared it. The package now has two classes named `Search`, one of them internal, so the snapshot takes each name from the module that the index exports it from, and `fitness.py` refuses a root export that names no module.

Mutation controls, each run by hand on the rebased code and caught by the suite of its module:
- 97 in the harness, 19 in the wiring, 30 in the host and 8 in the grammar (`HARNESS_TYPESCRIPT`). They cover the rules that the Python and C# controls hold and what only this runtime does. The first of the wiring lets an unwired tool run, and six tests fail;
- seven in reference application A (`REFERENCE_TYPESCRIPT`), the same as in the other two languages;
- 18 older controls of the grammar, which moved with it, and one of `tools.ts` that was reworded.

Some survived at first, and each showed a gap in the tests or dead code:
- the limit of a rule's id, the note of a failed handler, the verdict of a violation beside an unfinished case, the count of failed treatments and the stop of a parallel search after a shared object had no test;
- the test that an instrumented function keeps its name asserted inside the scenario, where the engine turns a failed assertion into the arm's outcome, and nobody read that outcome;
- a flag in the key that groups findings could not matter (R-OUT-6), and was removed.

Remaining for #89 after these slices, besides `perturb init --agent`, which [the next one](#a-typescript-scaffold-89) adds:
- constructed OpenAI Agents tools;
- a raw function under the name of a registered tool, which `wireModel` cannot tell from the wired one (`assertWiredTools` checks a map);
- running the parallel tool calls of one answer as a gather, so that a search can reorder them with `defer`;
- a live run of the Node.js host, and hosts on other JavaScript frameworks.

### A TypeScript scaffold (#89)

Decision ([ADR 0057, amendment](adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89)): `perturb init --agent plain|openai|openai-agents` in the TypeScript command line writes `toy-agent.mts` and `perturb-host.mts`, which Node.js runs as they are. `plain` is the agent of the other two languages. `openai` is a tool loop on the official OpenAI SDK, and `openai-agents` is an agent of the OpenAI Agents SDK, both on the scripted model. The files are `.mts` because npm 12 writes `"type": "commonjs"`, under which a `.ts` file with an `import` does not load.

Measured on the workstation:
- The plain agent printed Python's lines for `capabilities` and for `explore` of both variants (22, 7 and 21 lines). From the packed tarball and the wheel, `install.py --runtime python --runtime typescript` then required the same bytes for all six commands, and ran the other two agents on the linked `openai` 7.80.0 and `@openai/agents` 0.25.0. It took 40 seconds.
- The main variants have no finding in 17 candidates (`plain`) and 59 (on a model). The broken ones have `response_loss on issue_refund #1` in 11 and 53, and on a model `repeated_call on model #2` first, as in Python and C#.
- The new suite has six tests and takes 9 seconds. It, the argument suite (57 tests) and the tools suite (39) also pass on Node.js 24.22.1 and 26.15.1.

What the scaffold found: `instrumentTools` defined the wrapped `execute` as not enumerable. `tool({ name, ...options })`, the usual way to name a tool of the OpenAI Agents SDK, then built a tool with nothing to run. Discovery hands out the definitions themselves, so the capability report still called the tool wired, and the control failed in every arm. The wrapper is now as enumerable as the original. A spread therefore carries it along, so the adapter knows an instrumented definition by its function and refuses to wire one twice ([ADR 0077](adr/0077-typescript-tools.md)).

Mutation controls, each run by hand and caught by its suite: two in the grammar, two in the command line, four in the templates and two in `tools.ts`. One did not compile at first, because TypeScript does not narrow a type in a branch that cannot run, and was reworded.

Remaining for #89 after this slice, besides the parallel tool calls, which [the next one](#parallel-tool-calls-in-the-typescript-harness-89) groups:
- constructed OpenAI Agents tools;
- a raw function under the name of a registered tool, which `wireModel` cannot tell from the wired one;
- a live run of the Node.js host, and hosts and scaffolds on other JavaScript frameworks.

### Parallel tool calls in the TypeScript harness (#89)

Decision ([ADR 0067, amendment](adr/0067-parallel-tool-calls.md#amendment-the-typescript-harness-89)): the tool calls of one answer that start together run as one gather, so a search can reorder them with `defer`. JavaScript has no middleware between an answer and its tools, so two seams share the work. `wireModel` reads each answer as the agent reads it and gives its calls their places. `wireTools` finds its call by the id that the Vercel AI SDK, the OpenAI Agents SDK or LangChain passes to the tool, or by the tool and its input in a loop that passes none. `capabilities()` says "supported" only when both are wired.

Measured on the workstation:
- The release and hold case of the Python and C# suites, on the OpenAI Agents SDK over both APIs, streamed or not: 40 candidates each, three of them with `defer`. `defer on release #1` oversells on the broken ledger. The fixed ledger has no finding but the unanswered request after a failed model call, as in the other two languages.
- The negative control, a loop that runs the calls one after another: 37 candidates, none with `defer`, and no call records `gather`.
- Reference application A runs its calls one after another. The 35 files of its three searches are the same bytes before and after the change.
- Reading a stream of 20,003 events takes 125 ms, against 22 ms unread: about 5 µs per event.

What the work showed:
- A wired tool is one operation, and the engine refuses an operation inside another with or without grouping. So grouping ends no arm of a `wireTools` agent that passed before, which ADR 0067 warns of for middleware.
- A client can run the tools before its stream ends. The calls therefore get their places at the event that completes the answer, not at the end of the body.

Mutation controls, each run by hand and caught by the suite of its module: eight in the harness, five in the tools and eleven in the model seam. The scan found one older control whose line had moved, and it was reworded. Another left a symbol unused at first, so it did not compile.

Remaining for #89 after this slice, besides the first two, which [the next one](#tools-an-sdk-built-and-unwired-functions-in-typescript-89) settles:
- constructed OpenAI Agents tools;
- a raw function under the name of a registered tool, which `wireModel` cannot tell from the wired one;
- a live run of the Node.js host, and hosts and scaffolds on other JavaScript frameworks.

### Tools an SDK built, and unwired functions, in TypeScript (#89)

Decision ([ADR 0077, amendment](adr/0077-typescript-tools.md#amendment-tools-that-an-sdk-built-89)): `wireTools` wires a local `shellTool` and an `applyPatchTool` of the OpenAI Agents SDK through the methods of the host's shell and editor, because the SDK's runner awaits them and tells the model what they throw. What `tool()`, `agent.asTool()` or `computerTool()` built, and the tools that the provider runs, are refused at discovery, each with what to do instead.

Decision ([ADR 0087, amendment](adr/0087-typescript-attach-harness.md#amendment-a-function-that-the-harness-did-not-wire-89)): `wireModel` reads every tool that a request or its conversation offers, not only functions. Two rules find a function that runs unwired under the name of a wired tool. Until the agent's work in an arm ends, the definitions that `wireTools` was given refuse to run outside an operation. And a write whose record changes after an answer asked for it, though the arm recorded nothing in between, ran outside Perturb.

What the work showed:
- **An open gap.** A request could offer a local shell, an editor or a computer, and the harness said nothing: those tools ran on the host while `capabilities()` listed only the wired ones. Ten new cases of `fetch.test.ts` failed before the change.
- **No counterpart to port.** Python and C# have no check of a raw function under a wired tool's name. Their adapters that own the tool loop see every call. `wire_tools` and `wiring.Tool` do not see a raw one.
- **What is no proof.** A call that the agent answered without running its tool is not a defect. Frameworks do that for invalid arguments, a rejected approval or a call they have answered before. So a read through another copy of its function stays unseen, and the ADR says so.

Measured on the workstation:
- On the real runner of `@openai/agents` 0.25.0, offline: a shell and an editor make four writes in the control, and the model is told of a lost reply and of a failure as the SDK reports them.
- An agent used as a tool, stated with `wiring.offer`, runs its own two wired tools as a gather.
- Reference application A writes the same 35 files, byte for byte, before and after the change.

Mutation controls, each run by hand and caught by the suite of its module: 26 new ones, and nine older ones whose lines moved. One survived at first: the test of a failing probe could not tell a broken answer from a refused call, and now it can.

A review of the second rule found a false alarm before it shipped: a wired tool that is still running when the answer asks for a write can move the record later, with nothing more recorded. The harness now takes no reading while an operation runs, and a test holds it.

Remaining for #89 after this slice, besides the Vercel AI SDK, which [the next one](#the-vercel-ai-sdk-scaffold-and-host-89) adds:
- a live run of the Node.js host;
- hosts and scaffolds on other JavaScript frameworks.

### The Vercel AI SDK: scaffold and host (#89)

Decision ([ADR 0057, amendment](adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89)): `perturb init --agent ai-sdk` writes the toy agent on the Vercel AI SDK. The harness needs no adapter for that SDK: `wireTools` takes its tools, and `wireModel` is the `fetch` of its OpenAI provider. `@ai-sdk/openai` 4.0.145 is a new development dependency and the only package that the lock file gained.

Decision ([ADR 0085, amendment](adr/0085-a-nodejs-agent-host.md#amendment-the-vercel-ai-sdk-host-89)): [`typescript/hosts/refund_ai_sdk.ts`](../typescript/hosts/refund_ai_sdk.ts) runs the reference refund agent on `generateText`. The workload that it shares with the OpenAI Agents host moved to [`refund.ts`](../typescript/hosts/refund.ts), and a host adds only its framework's loop. The host matrix grows from 28 to 30 framework, language and API hosts, and from 676 to 714 runs.

What the work showed:
- **A fault that was not faithful.** The first exploration reported a false way to refund twice: `cut` on model #3. The SDK does retry a body that a server really cut, by the code of the error's cause, and the three TypeScript wire adapters gave no cause. They now do ([ADR 0038, slice 5a](adr/0038-typescript-engine.md#slice-5a-model-faults-over-fetch)). Only a framework that reads the cause could show it.
- **A timeout is not retried.** The same exploration was incomplete, because the SDK passes `fetch`'s `TimeoutError` on after one request, outside its own error class. A local server that never answers gives the same result, so the fault was right and the host was wrong. After the refund, the broken host now runs the agent again on it and refunds twice, a finding of this SDK alone.

Measured on the workstation, offline, Node.js 22.23.2:
- The 38 runs of each Node.js host: the OpenAI Agents host writes the records it wrote before its workload moved, and the AI SDK host writes the same ones wherever the frameworks must agree. Each passes the checks of `conformance/adapters.py` that concern it.
- Six recorded scripts replay alike on both APIs. On the script that diverges, the AI SDK answers the model with an error, as Agent Framework does, where the OpenAI Agents SDK ends its run.
- The error of a lost connection equals that of a local server that closes its connection on Node.js 22, 24 and 26.

Mutation controls, each run by hand and caught by the suite of its module: eight new ones, and one older one whose line changed.

Remaining for #89 after this slice, besides LangGraph.js, which [the next one](#langgraphjs-scaffold-and-host-89) adds:
- a live run of a Node.js host.

### LangGraph.js: scaffold and host (#89)

Decision ([ADR 0057, amendment](adr/0057-host-command-line.md#amendment-the-typescript-scaffold-89)): `perturb init --agent langgraph` in the TypeScript command line writes the toy agent of Python's command of that name, on `@langchain/langgraph` 1.8.2 with the `ChatOpenAI` of `@langchain/openai` 1.9.1. `wireTools` takes its LangChain tools, and `wireModel` is the `fetch` of its chat model. LangGraph's `ToolNode` starts an answer's calls together, and they run as a gather with no further change.

Decision ([ADR 0085, amendment](adr/0085-a-nodejs-agent-host.md#amendment-the-langgraphjs-host-89)): [`typescript/hosts/refund_langgraph.ts`](../typescript/hosts/refund_langgraph.ts) runs the reference refund agent as the Python LangGraph host does, on both model APIs. The host matrix grows from 30 to 32 framework, language and API hosts, and from 714 to 752 runs. The two packages and the nine behind them are development dependencies under the MIT license.

What the work showed:
- **The other half of an unfaithful fault.** LangChain retries a lost connection only in the words that `fetch` itself uses. Perturb's `cut` had the right cause since the Vercel AI SDK host, and still its own words. With those, the exploration reports a false way to refund twice. The TypeScript adapters now give `fetch`'s error whole, and their tests compare the words too.
- **Nothing of its own to find.** The exploration finds the five that every framework finds. LangChain repeats the whole call, the reading of the body included, so it retries what the OpenAI SDK for Node.js and the Vercel AI SDK each leave to the agent.
- **A 429 needs its header.** LangChain does not retry a 429 without a `Retry-After`. The faults send one unless `retryAfter` is false, and a test pins both.
- **A trap in the gate, seen before it closed.** The first test of LangSmith read an experiment that the scratch copy of the mutation gate does not hold, so the gate's baseline would have failed. The test now writes its own.

Measured on the workstation, offline, Node.js 22.23.2:
- The Python and JavaScript LangGraph hosts, each in its locked environment, gave equal records in all 34 runs, and equal candidates in the four explorations.
- The 38 runs take 483 s in sum, against 54 s on the OpenAI Agents SDK. 370 s of that are the four `model-outage` runs, in which LangChain waits out its own back-off.
- Six recorded scripts replay as the reference requires, the one that diverges included.
- With `LANGSMITH_TRACING` set, neither the scaffold nor the host sent anything to a local endpoint. Without the line that deletes the variable, both did.

Mutation controls, each run by hand and rejected by the gate's own function: six new ones, and seven older ones whose lines changed.

Remaining for #89:
- a live run of a Node.js host.

## Resume here

1. Read [AGENTS.md](../AGENTS.md), the [known limitations](known-limitations.md), the [1.0.0 reviews](reviews/1.0.0.md) and the review logs for [1.1](reviews/1.1.0.md), [1.2](reviews/1.2.0.md), [1.3](reviews/1.3.0.md), [1.4](reviews/1.4.0.md), [1.5](reviews/1.5.0.md), [1.6](reviews/1.6.0.md), [1.7](reviews/1.7.0.md), [1.8](reviews/1.8.0.md), [1.9](reviews/1.9.0.md), [1.10](reviews/1.10.0.md), [1.11](reviews/1.11.0.md), [1.12](reviews/1.12.0.md), [1.14](reviews/1.14.0.md), [1.15](reviews/1.15.0.md) and [1.16](reviews/1.16.0.md), the [adoption review log](reviews/adoption.md), the [TypeScript review log](reviews/typescript.md), the [2.0 roadmap review](reviews/2.0.0-roadmap.md) and the [second 2.0 review](reviews/2.0.0-review.md).
2. Run `python scripts/qualify.py --quick` from a virtual environment before a commit, and the full gate on the hosted CI with `python scripts/cloud.py` (or a pull request); every job must pass before a change merges. Run the full gate locally only on a dedicated machine. If your pip configuration delays new releases (for example `uploaded-prior-to`), set `PIP_CONFIG_FILE` to the null device for the run: the locks pin exact artifacts by hash. `--quick` needs Node.js 22 or later with npm on `PATH`.
3. For a [live batch](integrations.md#live-batches), commit first, then use `integrations/agents/live.py` with fresh output per host and deployment. Review the records before adding them to `integrations/agents/results` and regenerate the tables with `integrations/agents/table.py --write README.md docs/integrations.md`.
4. Pick the next roadmap item and write its exit test first.
