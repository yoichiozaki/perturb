# 0077 - TypeScript tool definitions

**Accepted in part.** TypeScript can copy and instrument a map of definitions
whose `execute` function is exposed, and the tested LangChain
`DynamicStructuredTool` through `_call`. Keys name registered operations.
The host supplies a probe for every instrumented write and may supply a
replacement fixture for a read. Calls, reads and writes use the native session
and preserve its fault and late-work scheduling.

The adapter does not import an SDK. It refuses an unregistered definition, a
missing probe, an async generator definition or a definition whose execution
it cannot intercept. Synchronous methods are accepted but their instrumented
counterparts always return promises; `InstrumentedTools` expresses that
mapped return type. Async iterable results are refused before they can be
mistaken for completed tool calls. The OpenAI Agents SDK's constructed tool
exposes `invoke` but closes over its
`execute` function and handles execution errors within that method. Wrapping
`invoke` cannot reliably distinguish a successful write from a failed write
whose error became a tool response. Until an interception seam preserves that
distinction, such tools are refused, not reported as observed.
An options object with an exposed `execute` can instead be instrumented
before the host constructs the OpenAI Agents SDK tool.

The tested LangChain `_call` entry point is an ordinary JavaScript function
that returns an asynchronous result, so refusing every non-`AsyncFunction`
would reject this SDK shape. TypeScript instead makes every wrapper async and
publishes the mapped promise return type. This differs from Python's stricter
async-function requirement; the runtimes' accepted synchronous-tool policy is
not unified by this slice.

`assertWiredTools` checks a host-supplied complete map, refusing raw, renamed,
replaced or cross-session definitions as infrastructure errors even when the
host catches the exception. It returns a frozen map snapshot; definitions
themselves remain mutable and must not be changed after checking. The host must
pass that snapshot to the agent, or check OpenAI options before constructing
the SDK tools.

Commit probes and fixtures must be plain objects. Every own string-keyed
value is checked, including non-enumerable properties; symbol keys and
accessors are refused.

A wrapped method is as enumerable as the definition's own, because an SDK's
tool is often built from a spread, `tool({ name, ...definition })`. A wrapper
that was not enumerable disappeared from it: the SDK's tool had nothing to run,
while the harness's discovery, which hands out the definitions themselves, still
reported it wired. A spread is a new object, so the adapter knows an
instrumented definition by its method, and refuses to instrument one again,
which would record each call twice. `assertWiredTools` still accepts only the
returned definitions.

The engine cannot observe an arbitrary JavaScript call through an original
function: such a call never enters the session or adapter. The check cannot
detect tools omitted from the supplied map, alternative entry points, captured
originals, or changes made after checking. In the attach harness
([ADR 0087](0087-typescript-attach-harness.md)), `wireTools` offers the map
while the harness discovers the agent, and `wireModel` refuses a request that
offers the model any other tool. SDK-specific tests are offline and do not
claim live service interoperability.
