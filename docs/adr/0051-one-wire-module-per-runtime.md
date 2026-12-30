# 0051 - One wire module per runtime

**Accepted.** Each runtime has one internal wire module that holds what its
wire adapters read and compute alike: Python's `perturb/adapters/_wire.py`,
C#'s `Perturb/Adapters/Wire.cs` and TypeScript's `src/wire.ts`
([#69](https://github.com/yoichiozaki/perturb/issues/69)). An adapter may
import the core, the standard library, its own vendor package and that module,
and nothing else; the module imports only the core and the standard library.
This changes no behavior and no public API.

## Context

- The MCP and A2A adapters of each runtime held identical copies of the same
  helpers: computing an endpoint, reading a JSON-RPC body under one depth and
  one number rule, writing it back unchanged, and probing whether a write
  settled. The HTTP transport, `fetch.ts` and C#'s model response reader
  repeated the depth and digit limits. The fitness gate made the copies
  necessary: an adapter could import only the core, so the first Python draft
  of 1.5.0 moved a shared rewrite into the transport ([review
  1.5.0](../reviews/1.5.0.md)).
- Two copies can drift. They agreed only because the mutation controls ran
  each copy, which doubled those controls: 38 Python, 56 TypeScript and 27 C#
  controls covered helpers that had one meaning.

## Decision

- **Python.** `_wire.py` holds 35 definitions that were identical in `mcp.py`
  and `a2a.py`: the request and response type variables and protocols, the
  endpoint steps, the write probes and the JSON readers and writers.
  `transport.py` imports the request and response types and the depth, digit,
  constant and library helpers from it.
- **TypeScript.** `wire.ts` holds 35 declarations that were identical in
  `mcp.ts` and `a2a.ts`; `fetch.ts` takes the depth, digits, body reader and
  the dropped headers from it. It has no import. The public `Fetch`, `Probe`
  and `Fixture` types stay in each adapter, so the declarations do not change,
  and neither `index.ts` nor the package's exports name the module.
- **C#.** `internal static class Wire` holds 16 members of `McpWireHandler`:
  the endpoint steps, the write probe, the body reader and the JSON readers
  and writers. `ModelResponses` held an identical number check and now uses
  `Wire`'s. `McpWireHandler`, `A2AWireHandler` and `ModelResponses` use
  them with `using static Perturb.Adapters.Wire;`. A private core field that
  was also named `Wire` is now `WireRoles`.
- **Fitness.** `conformance/fitness.py` lets a Python adapter import `._wire`
  and no other sibling, and refuses any sibling import in `_wire.py`; it lets a
  TypeScript adapter import `./wire.js` and refuses `wire.ts` importing an
  adapter or a vendor package, `index.ts` exporting it and an export path for
  it; and it lets a C# adapter name `Wire` and `using static
  Perturb.Adapters.Wire` while `Wire.cs` names no adapter type. Each rule has
  negative controls in the gate.
- **Mutation controls.** One control per helper per runtime: 21 Python
  controls replace 38, 31 TypeScript controls replace 56, and 13 C# controls
  replace 27. The C# oracle runs the MCP and A2A tests together, so a mutant
  of `Wire.cs` is caught by either; the proposal tests catch the number rule's
  sign. A stale C# control of `HarnessReports.cs`, left by #68, now mutates
  the authored cause and is caught.

## Consequences

- An adapter still cannot import another adapter, so a vendor package stays in
  the one adapter that needs it.
- `tools.py` and `agent_framework.py` keep their own copies of five helpers
  (`Probe`, `Fixture`, `_observe`, `_changed`, `_settled`) while
  [#98](https://github.com/yoichiozaki/perturb/pull/98) changes `tools.py`; a
  later change can move them.
- A proposal fixture is read as a `JsonNode` in C#, so `ModelResponses`
  keeps its own walk of the fixture and shares only the limits and the number
  check.
