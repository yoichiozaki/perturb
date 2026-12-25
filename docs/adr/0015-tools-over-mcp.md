# 0015 — Tools over MCP

**Accepted for 1.7.0.** The adapters derive the operations of an MCP server's tools from the tools' annotations: `read` for a tool annotated `readOnlyHint: true`, `write` for any other. A host registers them, merged with its own operations, instead of restating them. Definitions, records and the tool adapters keep their shape.

## Why

A tool that an agent gets from a Model Context Protocol server is described by the server: its name, its input schema and, since the 2025-03-26 revision of the protocol, its annotations. `readOnlyHint` says whether the tool changes its environment; the protocol's default is that it may. Perturb needs the same fact for each operation, because `response_loss` applies only to a write that committed and `replace` only to a read. Until now a host restated it by hand for every tool. That copy drifts when the server changes a tool, and it can disagree with the server without anyone noticing: a host that registers a tool as a read never explores a lost response on it, even if the server says the tool writes.

## Decision

1. **The hint alone decides.** A tool annotated `readOnlyHint: true` is a `read`; every other tool is a `write`, including one with no annotations, empty annotations or a null hint, as the protocol assumes. `destructiveHint`, `idempotentHint` and `openWorldHint` do not change the capability: a write that the server calls idempotent can still lose its response, and whether the agent then writes twice is what an experiment measures.
2. **Wire JSON or SDK objects.** Python's `perturb.adapters.mcp.operations(tools, registered=...)` takes a `tools/list` result or its list of tools, as wire JSON or as the `mcp` package's objects, whose hint is `read_only_hint` from 2.0 and `readOnlyHint` before. C#'s `McpTools.Operations(tools, registered)` in `Perturb.Adapters` takes the JSON, or each tool's name and `readOnlyHint`, which an `McpClientTool` exposes as `ProtocolTool.Annotations?.ReadOnlyHint`. Neither needs an MCP package, so the core stays free of vendors.
3. **Refuse what cannot be an operation.** A tool's name must be an operation name: a letter, then up to 63 letters, digits, `_`, `.` or `-`. The protocol allows 128 characters and a leading digit or underscore; such a tool must be renamed on the client. A name listed twice, a tool without a name, a hint that is not a boolean and annotations that are not an object are refused. A `tools/list` result with a `nextCursor` is one page of several, and is refused rather than read as the whole server.
4. **Refuse a disagreement with the host.** The operations follow those in `registered`, such as the model's `call`, in their order. A tool that `registered` already names with the same capability keeps its place. One that it names as a `call` stays a call: the host has chosen not to claim a read or a write, as for a write whose effect it cannot observe with a commit probe. One that it names as the other of `read` and `write` is refused, because the host and the server disagree about whether the tool writes.
5. **One fixture.** [`conformance/mcp-tools.json`](../../conformance/mcp-tools.json) lists accepted tool lists with the operations both SDKs must derive, in order, and rejected lists that both must refuse.

## The exit test

- Both test suites derive the operations of the fixture's 4 accepted lists, in order: a `tools/list` result with every kind of annotation, a bare list with empty and null annotations and a null hint, tools that the host registered as calls, and an empty result. Both refuse its 12 rejected lists.
- Python derives the same operations from objects with `read_only_hint` and with `readOnlyHint`, and from a result object, and refuses a result object with a next cursor. C# derives them from names and hints.
- Against the real `mcp` 2.3.0 package, the `ListToolsResult` of an in-memory server, its `tools` and its wire JSON give the same operations.

## Limits

- **Annotations are hints.** The protocol says that a client must not trust annotations from a server it does not trust. A server that marks a writing tool read-only makes Perturb treat it as a read: `response_loss` is not explored there, and `replace` is. Register the tool yourself, and `operations` refuses the server's claim when it disagrees.
- **A write still needs a commit probe.** The tool adapters refuse a write without one. For a tool whose effect the host cannot observe, register it as a `call` in `registered`; exploration then never tries `response_loss` on it.
- **Names, not titles.** The operation is the tool's protocol name, not its title or a name the client gave it with `WithName`.

## Rejected alternatives

- **`destructiveHint: false` as a read.** A non-destructive write, such as one that appends, still changes the system of record and can lose its response.
- **A dependency on the MCP SDKs.** It would tie the core packages to two fast-moving SDKs for a function that reads one boolean.
