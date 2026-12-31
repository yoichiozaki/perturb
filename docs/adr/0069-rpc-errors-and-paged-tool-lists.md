# 0069 - JSON-RPC errors after the tool ran, and paged tool lists

**Accepted.** The MCP wire adapters (`WireTransport`, `McpWireHandler`,
`wireFetch`) gain `rpc_error`: the tool call is sent, so the server runs it
and a write commits, and the client then reads a JSON-RPC error in place of
the server's result. The operations of an MCP server's tools can come from
every page of a paged `tools/list` result
([#84](https://github.com/yoichiozaki/perturb/issues/84), slice C).
Definitions, records and readers keep their shape. The reference hosts' own
kind of the same name, which answers an error instead of running the tool, is
now `server_rpc_error`.

## Context

- "The server said the refund failed, the agent asked again, and the customer
  got two refunds." A server can fail after its tool ran: a crash while it
  writes the result, a downstream timeout after the commit, a result it cannot
  serialize. It then answers a JSON-RPC error, which every MCP client raises.
  `fail` does not send the call, so it leaves no effect, and `session_lost`
  also ends the session, which the .NET client does not recover from.
- Since 1.7.3 the reference hosts have had a kind called `rpc_error` that
  makes their server answer a JSON-RPC error instead of running the tool
  ([ADR 0015](0015-tools-over-mcp.md)). It stays in the hosts, under a name
  that does not hide the adapters' kind: a host merges the adapters' handlers
  with its own, and the later one wins.
- A server with many tools pages its `tools/list` result: every page but the
  last states a `nextCursor`. The adapters refused such a page, so a host had
  to join the pages' tools itself and lost the check that it had them all.

## Decision

`rpc_error` acts in the `response` phase of a tool call through the wire
adapter and fails closed on any other call, as `session_lost` does. The
adapter sends the request, reads the server's whole answer and then:

- passes a status outside 2xx unchanged and records the injection
  `ineffective`;
- for `application/json`, replaces a JSON-RPC response with `result` by
  `{"jsonrpc":"2.0","id":<the request's id>,"error":{"code":-32603,"message":
  "Perturb injected rpc_error: the server failed after the tool ran"}}`, and
  passes one with `error` unchanged;
- for `text/event-stream`, lets the first event whose data is a JSON-RPC
  response decide: a result's data lines become one `data: <error>` line in
  their place, and every other line and event is kept; an error, or a stream
  without a response, passes unchanged;
- ends the arm as Infrastructure Error for a 2xx answer of any other media
  type, or a JSON answer that is not a JSON-RPC response, because no result
  can be read from it.

A JSON-RPC response is a JSON object without `method`, with `result` or
`error`, nested at most 64 deep, as the A2A adapters read a remote agent's
answer; an event that is not one is kept as it is. A text that is not UTF-8
ends the arm as Infrastructure Error, and the reason reads alike in the three
runtimes. The media type is the `Content-Type` before any parameter, compared
without case. The answer keeps its status and headers, except `Content-Length`. A
later rule that ends the call first (`fail`, `timeout`, `response_loss`), a
`replace` that answers a read without sending it, and a `session_lost` whose
404 replaces the answer leave `rpc_error` `ineffective`. Exploration offers it
on every tool call through the adapters, as `session_lost`.

`operations()` takes a `tools/list` result, a list of every page of one in
order, or a list of tools, as JSON or SDK objects. A page has `tools` and no
`name`. Every page but the last must state a `nextCursor` and the last must
not; a name may appear once across the pages. A list that mixes pages and
tools is a list of tools, so its page is refused as a tool.

## Consequences

- `conformance/mcp-wire.json` gains 13 cases, 66 in all, with four server
  modes (`stream`, `serves`, `media` and `depth`) and the client's `rpcError`,
  `notices` and the injections' `exposures`. `conformance/mcp-tools.json`
  gains 2 accepted and 4 rejected paging cases.
- Each official client raises the error and keeps its session. Python `mcp`
  2.3.0 raises `MCPError` with the injected message, and Agent Framework
  Python gives the model `Error: Function failed.`. The .NET
  `ModelContextProtocol` 2.4.1 client throws `McpProtocolException` with
  "Request failed (remote): " before the message, and Agent Framework .NET
  gives the model the same text as Python. The TypeScript SDK 1.32.3 rejects
  `callTool` with `McpError`, code -32603. The .NET and TypeScript servers
  answered each tool call as an event stream, so those clients met the
  stream's swap.
- Exploring `safety.json` on the wire hosts tries `rpc_error` at both tool
  calls, 51 candidates in all. The broken hosts refund again after one on
  `issue_refund` #1, and the fixed hosts read the status first.
- `server-error.json` names the hosts' kind `server_rpc_error`, and its
  records name the injection so. Before, the .NET host merged
  `McpWireHandler.Faults` after its own kinds, so a later kind of the same
  name would have replaced the host's.
- C# gains `McpTools.Operations(pages, registered)`, which takes each page's
  `nextCursor` and its tools' names and hints; the other overloads keep their
  signatures. Python `operations()` and TypeScript `operations()` take the
  pages in the argument they had.
