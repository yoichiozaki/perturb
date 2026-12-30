# Build it yourself, or use Perturb

You can build every part of Perturb from tools you probably have: a mock library, an HTTP stub, a resilience policy, a TCP proxy, a fake clock and a test runner. This page says, for each part, how you would build it, what makes that hard to get right, what Perturb does instead, what you gain and when your own version is enough.

**Evidence as of 2026-12-29.** Each difficulty is either a test in [`samples/diy`](../samples/diy/test_diy.py) that passes, run on a refund desk that does not import Perturb, or a statement in the tool's own documentation, linked where it is made. `python -m pytest samples/diy` runs the tests, and `scripts/qualify.py` runs them on every change. The other tools were not run here except `unittest.mock`. A capability missing from a cited page may still exist in the product.

## In one table

| You need | Usual way to build it | What makes it hard | Perturb |
|---|---|---|---|
| [A reply lost after the write committed](#a-reply-lost-after-the-write-committed) | A mock whose side effect calls the tool, then raises | The usual timeout mock raises *before* the write, so the defect passes; the test must know that each tool committed | `response_loss` fires only after a commit probe saw the write |
| [Proof that the fault fired](#proof-that-the-fault-fired) | `assert mock.await_count`, `.done()`, `VerifyNoOutstandingExpectation()` | Each library has its own default, and several let an unused mock pass | A fault that never fired makes the trial Not Exercised, never passed |
| [A control for every fault](#a-control-for-every-fault) | A second test without the fault | Kept in step by hand; a fault test alone can pass a desk that is broken without any fault | Every trial runs its control first; a failed control blames no fault |
| [Checks on the effect, not the answer](#checks-on-the-effect-not-the-answer) | Assertions on a fake store, or an evaluation tool | Evaluation tools grade answers and traces; they do not inject dependency faults | Checks on metrics, facts and marks from state the agent cannot write |
| [Faults nobody thought of](#faults-nobody-thought-of) | Random injection, property-based tests | A rate of 0.001 rarely hits the call that matters; the test still writes every fault | `explore` tries every effect at every call, states what it skipped and writes each finding as a test |
| [A gate for new failures](#a-gate-for-new-failures) | `xfail` markers or a list of known failures | "The same failure" is a judgment, and a hand-edited list hides regressions | `compare-search` fails only on a new fault set, from two verified searches |
| [The SDK's own retries](#the-sdks-own-retries) | Patch the transport, not the SDK method | Patching the method skips the retries; the transport differs per SDK version | Adapters fault the HTTP transport, the MCP and A2A wire, or the tool, below the SDK |
| [A run you can trust and repeat](#a-run-you-can-trust-and-repeat) | Cassettes and a seed | Default matchers ignore the body; a seed covers only the random source that uses it | A seeded schedule, a record every reader re-derives, and the same bytes in three runtimes |
| [A failure rate, not one pass](#a-failure-rate-not-one-pass) | Run it N times and count | Choosing N and reading the count | Wilson and Newcombe intervals, pooled runs and a declared tolerance |
| [Time](#time) | `freezegun`, `time-machine`, `FakeTimeProvider`, fake timers | Each controls a different clock | A virtual clock for outages, with its own limits |
| [Python, C# and TypeScript](#python-c-and-typescript) | One set of tools per language | Different defaults per language | One contract, three native engines, the same records |

## A reply lost after the write committed

**Need.** The costliest failure of an agent that writes is a write that happened but whose reply never came back: the agent retries, refunds twice, and tells the customer the refund is done, which is true.

**Build it yourself.**

- Python: [`unittest.mock`](https://docs.python.org/3/library/unittest.mock.html#unittest.mock.Mock.side_effect) with a `side_effect` that awaits the real tool and then raises.
- .NET: [Polly v8 chaos strategies](https://www.pollydocs.org/chaos/) or [WireMock.Net scenarios](https://wiremock.org/dotnet/scenarios-and-states/).
- JavaScript: an [MSW](https://mswjs.io/docs/sse/) or [nock](https://www.nockjs.dev/) handler.
- Network: a downstream [Toxiproxy](https://github.com/Shopify/toxiproxy/blob/v2.13.0/README.md#L378-L392) toxic.

**What makes it hard.**

- The usual mock of a timeout raises *instead of* calling the tool. Nothing commits, the retry is the only refund, and the test passes the double-refund defect. It also cannot tell the broken desk from the fixed one ([`test_a_mocked_timeout_fails_before_the_write_so_the_blind_desk_passes`](../samples/diy/test_diy.py)).
- Calling the real tool first and then raising does find it ([`test_a_hand_written_lost_reply_finds_it`](../samples/diy/test_diy.py)). The test then owns the knowledge that the call committed, for every tool, and the customer's answer looks right in both desks.
- Polly's fault and outcome strategies [short-circuit the callback](https://www.pollydocs.org/chaos/outcome.html), and its behavior strategy [runs before it](https://www.pollydocs.org/chaos/behavior.html). A loss after the commit is custom code around the real operation.
- Toxiproxy acts on a connection, not on one HTTP request. In v2.13.0 its `-seed` flag [builds a generator that is discarded](https://github.com/Shopify/toxiproxy/blob/v2.13.0/cmd/server/server.go#L41-L42), while toxicity [draws from the global one](https://github.com/Shopify/toxiproxy/blob/v2.13.0/toxics/toxic.go#L90-L99).
- In every case a mock or proxy can *simulate* a committed write. Only independent evidence shows that a real one committed.

**Perturb.** `response_loss` lets the call run, waits for the commit probe to see the change in the system of record, and only then loses the reply. A lost reply on a tool that only reads is refused before any arm runs ([`test_perturb_loses_the_reply_only_after_the_ledger_changed`](../samples/diy/test_diy.py), [Commits](known-limitations.md#what-a-result-can-and-cannot-show)). The same fault acts on tool functions, Agent Framework middleware, MCP tool calls over Streamable HTTP and A2A messages ([integrations](integrations.md)).

**Gain.** One fault name instead of one hand-written loss per tool, a refusal where the fault is meaningless, and the same meaning on every boundary and in every language.

**Enough on your own** when one tool writes, you own its storage, and one test covers it.

## Proof that the fault fired

**Need.** A fault test that passes because the fault never happened proves nothing. It is common: the agent took another path, the request did not match, or the mock was never installed.

**Build it yourself.** Each library asks for it differently.

- `unittest.mock` [does not fail on an unused mock](https://docs.python.org/3/library/unittest.mock.html); assert `await_count`.
- [pytest-httpx](https://github.com/Colin-b/pytest_httpx/blob/1.0.0/README.md#L657-L680) fails at teardown on an unused response by default.
- RESPX checks that routes were called, except on the [unconfigured default `respx.mock` router](https://lundberg.github.io/respx/api/#configuration).
- nock needs [`.done()`](https://www.nockjs.dev/api/expectations.html), and MockHttp needs [`VerifyNoOutstandingExpectation()`](https://github.com/richardszalay/mockhttp/blob/master/README.md#L68-L109).
- MSW [warns and lets an unhandled request through](https://mswjs.io/api/setup-server/listen) by default.
- Polly [does not emit behavior telemetry](https://www.pollydocs.org/chaos/behavior.html) when the behavior throws.

**What makes it hard.** The assertion is one more line that every test must remember. On a request the agent never makes, the test passes without it ([`test_a_mock_that_is_never_awaited_lets_the_test_pass`](../samples/diy/test_diy.py)).

**Perturb.** A treatment in which a fault never fired is Not Exercised, and the run is incomplete (exit code 3), whatever the checks say. `perturb.dev/v3alpha1` goes further: an effect that fired but changed nothing, such as `malformed_arguments` on an answer without tool calls, is recorded as `ineffective`, and the trial is not counted as a pass.

**Gain.** "The fault reached the agent" is part of the verdict, not a convention.

## A control for every fault

**Need.** If the agent fails without any fault, a fault test is meaningless either way. It can blame the fault, or the fault can hide the defect.

**What makes it hard.** The eager desk refunds twice on every request. The hand-written lost-reply test passes it, because the lost reply lands on the extra refund and the desk stops after one. Only a separate run without the fault shows the bug ([`test_a_desk_that_fails_without_any_fault_is_caught_by_the_control`](../samples/diy/test_diy.py)).

**Perturb.** Every trial runs a control arm first: the same scenario without the fault. A failed control fails the run and its treatment never runs, so no fault is blamed or credited.

**Gain.** The control is not a second test to keep in step; it is the same definition.

## Checks on the effect, not the answer

**Need.** "The agent said it refunded" and "the ledger holds one refund" are different claims. Only the second is the business rule.

**Build it yourself.** Assertions on a fake store, or an evaluation tool. Evaluation tools check answers and traces: [DeepEval](https://deepeval.com/docs/metrics-tool-correctness) compares the tool calls made with the expected ones, and [promptfoo](https://www.promptfoo.dev/docs/configuration/expected-outputs/python/) can assert on trace spans. [promptfoo](https://www.promptfoo.dev/docs/red-team/), [DeepEval](https://deepeval.com/docs/metrics-tool-correctness), [Inspect AI](https://inspect.aisi.org.uk/tools-custom.html), [LangSmith](https://docs.langchain.com/langsmith/observability) and [Langfuse](https://langfuse.com/docs) do not document injecting a dependency fault, and LiteLLM's [`mock_response`](https://docs.litellm.ai/docs/completion/mock_requests) returns a canned completion.

**What makes it hard.** The reply reads the same for one refund and for two ([`test_a_hand_written_lost_reply_finds_it`](../samples/diy/test_diy.py)). An assertion on a fake store is code per test, and nothing stops it from reading state the agent can write.

**Perturb.** Checks are data: `max` and `min` over metrics measured from the system of record, `require`, `before` and `within` over marks, `changed` and `agrees` between two observations, `committed` against the record's own commits, `count`, `permits` and `reconciled` over facts the host reports from inside the operation, and semantic profiles for replies that must agree with the facts ([contract](../spec/contract.md), [facts and obligations](guide/facts.md#obligations-over-facts)). A reader recomputes every decision from the record.

**Gain.** Use an evaluation tool for answer quality and Perturb for the effect. They answer different questions.

## Faults nobody thought of

**Need.** The fault that breaks the agent is often one nobody wrote a test for.

**Build it yourself.**

- [Hypothesis stateful testing](https://hypothesis.readthedocs.io/en/latest/stateful.html) generates sequences of actions and shrinks a failing one, but the test implements each fault.
- [Coyote](https://github.com/microsoft/coyote) explores the schedules of instrumented C# code. Dependency faults are modeled by the test, and the project is [provided "as-is"](https://github.com/microsoft/coyote/blob/main/README.md#L98-L101).
- Random injection: Polly's [`InjectionRate`](https://www.pollydocs.org/api/Polly.Simmy.ChaosStrategyOptions.html) defaults to 0.001.

**What makes it hard.** Someone has to list every call and every fault that can act on it. A random rate rarely hits the one call that matters, and when it does, the failure has to be reproduced and kept.

**Perturb.** `perturb explore` runs the definition once, then tries `fail`, `timeout`, `response_loss` (on writes that committed), `defer` inside gathers, the kinds each adapter offers and the definition's own faults at every call. It combines them up to a depth, breadth first, within a budget, and writes each finding as a definition that reproduces it ([Explore faults](guide/explore.md)). On the DIY desk it found the lost refund reply and also a failed order lookup that nobody asked for. The written finding fails on the broken desk and passes on the fixed one ([`test_exploration_finds_faults_nobody_wrote_a_test_for`](../samples/diy/test_diy.py)). A `perturb.dev/v3alpha1` search states what it covered and what it skipped, by reason, and `verify-search` re-derives those counts ([What a search covered](guide/explore.md#what-a-search-covered)).

**Gain.** A failure found once becomes a regression test without anyone writing it, and a search says what it did not try.

## A gate for new failures

**Need.** A team with known findings cannot fail every pull request until all of them are fixed. It needs a gate that fails only on what the change broke.

**Build it yourself.** `xfail` markers, a skip list, or a snapshot of known failures.

**What makes it hard.** Deciding that a failure is "the same" as a known one is a judgment each team writes again. A list edited by hand is an allow-list for regressions, and a finding that stopped appearing is easy to call fixed when the call simply did not run.

**Perturb.** `perturb compare-search BASE AFTER` compares two verified searches of the same definition and fails only on a fault set that did not violate before. A known finding is persisting and does not fail the gate. A finding is fixed only when the same fault set ran and passed, and unresolved otherwise. It writes `changes.json` and a JUnit `changes.xml` ([Compare two searches in a pull request](guide/explore.md#compare-two-searches-in-a-pull-request), [ADR 0039](adr/0039-search-comparison.md)). Both inputs are verified first, so an inconsistently edited baseline is refused; protect the file by review.

**Gain.** A pull-request gate that a team can turn on while known findings remain, with a mechanical meaning of "new".

## The SDK's own retries

**Need.** The fault should hit the agent as production would: under the SDK, so the SDK's retries run. The OpenAI SDKs for [Python](https://github.com/openai/openai-python/blob/v3.76.1/README.md#L747-L751) and [Node.js](https://github.com/openai/openai-node/blob/main/README.md#L438-L442) retry connection errors and 408, 409, 429 and 5xx responses twice by default.

**What makes it hard.**

- Patching the SDK method [skips its retry loop](https://docs.python.org/3/library/unittest.mock.html#where-to-patch).
- Patching the transport works only if it is the transport the SDK uses. OpenAI Python v3 [defaults to HTTPX2](https://github.com/openai/openai-python/blob/v3.76.1/httpx2.md#L1-L5). [pytest-httpx 1.0](https://github.com/Colin-b/pytest_httpx/releases/tag/1.0.0) supports it, while RESPX documents HTTPX; we did not verify RESPX with HTTPX2.

**Perturb.** The HTTP adapters wrap the transport: `perturb.adapters.transport` for httpx and httpx2 in Python, `FaultHttpHandler` in .NET and `faultFetch` in TypeScript. The MCP and A2A adapters fault the wire under the protocol SDK, and the tool adapters fault the tool the framework calls ([integrations](integrations.md)). [SDK retry defaults](guide/model-http.md#sdk-retry-defaults) shows how to make one experiment mean the same thing when the SDKs retry differently.

## A run you can trust and repeat

**Need.** A failure you cannot reproduce cannot be fixed, and a result you cannot check is a claim.

**Build it yourself.** Cassettes and a seed: VCR.py, pytest-recording or Nock Back.

**What makes it hard.**

- VCR.py's default matchers [ignore the body](https://vcrpy.readthedocs.io/en/latest/configuration.html#request-matching).
- Record modes differ: VCR.py defaults to [`once`](https://vcrpy.readthedocs.io/en/latest/usage.html#record-modes), pytest-recording to [`none`](https://github.com/kiwicom/pytest-recording/blob/master/README.md#L65-L72), and Nock Back to [`dryrun`](https://www.nockjs.dev/guide/nock-back.html), which lets an unmatched request reach the network.
- A seed controls only the random source that uses it.

**Perturb.** A seed fixes the whole fault schedule. `run.json` records every call, injection, commit, metric and verdict, and `perturb replay` re-derives the verdict from it. The readers reject a record whose counts, order or verdict do not follow from its events. The Python, C# and TypeScript writers produce the same bytes for the same definition and seed, apart from the manifest that names the runtime, and CI compares them. Replay re-reads; it does not re-run the model ([Replay](known-limitations.md#what-a-result-can-and-cannot-show)).

## A failure rate, not one pass

**Need.** A live model passes some trials and fails others. One green run says little.

**Build it yourself.** A loop and a counter, then a decision about how many trials are enough.

**Perturb.** Every run reports the treatment failure rate with a 95% Wilson interval. `compare` adds Newcombe's interval and a paired McNemar test, and `pool` combines runs with different seeds. A `perturb.dev/v3alpha1` definition can declare `"sampling": "independent"` and a tolerance, so a run too small to rule that rate out is incomplete rather than passed ([measurement](measurement.md), [A pass states the failure rate it rules out](guide/measure.md#a-pass-states-the-failure-rate-it-rules-out)).

## Time

**Build it yourself.**

- [freezegun](https://github.com/spulec/freezegun/blob/master/README.rst#L234-L243) freezes `time.monotonic()` by default, which can stall `asyncio.sleep` unless `real_asyncio=True`.
- [time-machine](https://github.com/adamchainz/time-machine/blob/main/docs/changelog.rst#L105-L106) does not mock `monotonic`.
- [`FakeTimeProvider`](https://learn.microsoft.com/en-us/dotnet/core/extensions/timeprovider-testing) moves only code that takes a `TimeProvider`.
- [Jest](https://jestjs.io/docs/timer-mocks) and [Vitest](https://vitest.dev/guide/mocking/timers) fake timers control timers only.

**Perturb.** A `perturb.dev/v3alpha1` outage takes down the operations of a failure domain until a mark, a number of calls or a virtual duration, and `session.clock` moves virtual time through `delay` and the host's own waits ([Outages in virtual time](guide/time.md)). It has the same limit as the tools above: timers inside vendor SDKs still run in real time. Route waits through the clock and turn off SDK retries inside a domain ([limits](known-limitations.md#what-a-result-can-and-cannot-show)).

## Python, C# and TypeScript

**Build it yourself.** A team with agents in several languages builds the parts above once per language. Each language comes with its own defaults: unused mocks, unhandled requests, record modes and seeds, as the sections above show.

**Perturb.** One language-neutral [contract](../spec/contract.md), three native engines with no runtime dependency on each other, shared conformance vectors, a reference interpreter and mutation controls in all three. A record written by one runtime is verified by the other two ([TypeScript engine](../typescript/README.md)).

## Other agent chaos projects

Perturb is not the only project that injects faults into agents. Several projects published in 2026 document capabilities close to the ones above. We read their READMEs but did not run them:

- [RicoKomenda/agentic-chaos](https://github.com/RicoKomenda/agentic-chaos/blob/main/README.md#L183-L221) documents a `timeout_after_commit` fault, seeded runs and HTTPX2.
- [SmartAI/mcp-chaos](https://github.com/SmartAI/mcp-chaos/blob/main/README.md#L25-L40) is an MCP proxy with record, replay and duplicate-write detection.
- [DeepAgentLabs/agentic-chaos](https://github.com/DeepAgentLabs/agentic-chaos/blob/main/README.md#L437-L449) cuts and corrupts streams with a seeded probability.
- [genieincodebottle/llm-chaos-proxy](https://github.com/genieincodebottle/llm-chaos-proxy/blob/main/README.md#L7-L10), [floritange/AgentChaos](https://github.com/floritange/AgentChaos/blob/main/README.md#L54-L60), [IntelligentDDS/AgentChaos](https://github.com/IntelligentDDS/AgentChaos/blob/main/README.md#L7-L18) and [NithiN-1808/agentchaos](https://github.com/NithiN-1808/agentchaos/blob/main/README.md#L43-L45) fault model responses, tool calls or both.

The [research survey](research/landscape.md) covers more, including papers. If one of these fits your stack, judge it, and Perturb, by the same questions:

1. Does a lost reply follow a write that independent evidence shows committed?
2. Does a fault that never fired, or changed nothing, keep the test from passing?
3. Does every trial have a control?
4. Are checks made on the system of record, and recomputed by a reader?
5. Can it search for faults you did not list, and say what it skipped?
6. Can a pull request fail only on a new finding?
7. Does it mean the same thing in each language you use?

## When Perturb is not the tool

- **Infrastructure faults.** Partitions, pod kills, packet loss and cloud outages belong to Chaos Mesh, Azure Chaos Studio, AWS FIS or Toxiproxy. Perturb works in the process, at the agent's calls.
- **Answer quality.** Grading answers, red teaming prompts and scoring tool choice belong to evaluation tools. Perturb checks effects and declared facts.
- **One write, one test.** A hand-written lost reply around one tool you own is fine, as [`test_a_hand_written_lost_reply_finds_it`](../samples/diy/test_diy.py) shows.
- **What Perturb does not do yet.**
  - The virtual clock does not move timers inside SDKs.
  - `defer` reorders only calls made through `session.gather`.
  - Perturb exports no OpenTelemetry. The GenAI agent and tool conventions are still [in Development](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/execute-tool.md#L7-L30).
  - The TypeScript engine has no `attach` harness, scripted model or tool wiring yet.
  - Exploration tries only the effects it is given, never a value it was not given.
  - `compare-search` cannot gate the attach harness's searches yet, which are `v1`.
  - See [known limitations](known-limitations.md) and the [roadmap](../ROADMAP.md).
