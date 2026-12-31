# 0077 - TypeScript tool definitions

**Accepted in part.** TypeScript can copy and instrument a map of definitions
whose `execute` function is exposed, and the tested LangChain
`DynamicStructuredTool` through `_call`. Keys name registered operations.
The host supplies a probe for every instrumented write and may supply a
replacement fixture for a read. Calls, reads and writes use the native session
and preserve its fault and late-work scheduling.

The adapter does not import an SDK. It refuses an unregistered definition, a
missing probe and a definition whose execution it cannot intercept. The
OpenAI Agents SDK's constructed tool exposes `invoke` but closes over its
`execute` function and handles execution errors within that method. Wrapping
`invoke` cannot reliably distinguish a successful write from a failed write
whose error became a tool response. Until an interception seam preserves that
distinction, such tools are refused, not reported as observed.
An options object with an exposed `execute` can instead be instrumented
before the host constructs the OpenAI Agents SDK tool.

`assertWiredTools` checks a host-supplied complete map, refusing raw, renamed,
replaced or cross-session definitions as infrastructure errors even when the
host catches the exception. It returns a frozen map snapshot; definitions
themselves remain mutable and must not be changed after checking. The host must
pass that snapshot to the agent, or check OpenAI options before constructing
the SDK tools.

The engine cannot observe an arbitrary JavaScript call through an original
function: such a call never enters the session or adapter. The check cannot
detect tools omitted from the supplied map, alternative entry points, captured
originals, or changes made after checking. Automatic discovery and an owned
construction boundary remain for the TypeScript harness slice. SDK-specific
tests are offline and do not claim live service interoperability.
