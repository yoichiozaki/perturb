# 0035 - An MCP session lost stays lost

**Accepted for #39, slice D.** Once `session_lost` has told an MCP client
that its session is gone, the wire adapters answer every later request in
that session as a server that lost it would: 404, without reading or sending
it. Definitions, records, `explore.json` and the public API keep their shape
([#39](https://github.com/yoichiozaki/perturb/issues/39)).

## Context

`session_lost` ([ADR 0016](0016-faults-on-mcp-traffic.md)) sends a tool call,
so the server runs it, and answers 404 as for a session the server no longer
has. Only that one call was answered so. The server still had the session,
and the adapter passed every later request in it.

A client that keeps the session after a 404 therefore reached a server that
should no longer know it. The `mcp` package's Python client 2.3.0 does that:
it turns the 404 into `MCPError` "Session terminated" for that request only
and keeps the session id. Measured with its own `ClientSession` over the
reference refund server with sessions and the broken ledger:

- The client called `issue_refund` twice after `session_lost` on the first
  call.
- The second call went out with the same `Mcp-Session-Id`, and the server ran
  it, so the ledger held two refunds.
- The trace recorded the second call as an invocation with a commit, and the
  closing DELETE reached the server too.

A double effect that a real lost session cannot produce is a false finding.
Agent Framework does not meet it:

- Agent Framework Python reads the 404 as a lost connection and opens a new
  session.
- .NET's `ModelContextProtocol` 2.4.1 marks the session expired and fails
  every later call without sending it.

A host that uses the client directly, or any client that retries in place,
does meet it.

## Decision

- **A lost session is remembered.** When an adapter reports `session_lost`
  applied on a request that names a session, it remembers that session, for
  the life of the transport or handler, which is one arm. It does this after
  the report and before it returns the 404. A masked loss, one that a later
  rule or the exchange ended first and that is recorded `ineffective`, ends
  no session. So does one that a stop or a cancellation leaves `unknown`.
- **Every later request in it gets 404, unread.** A request that names a lost
  session gets 404 before anything else, whatever its method: a tool call,
  `tools/list`, an event stream's GET or the closing DELETE. The adapter does
  not read the request's body and does not send it. It applies no rule,
  records no event and reports no exposure. This is an explicit exception to
  "a tool call on the wire is an invocation". A request that would otherwise
  fail closed, such as a batch, an unregistered tool or a call that no answer
  could write back, gets the same 404. A retry in the lost session therefore
  does not count as a call: a rule for a tool's second call meets the first
  call of the next session.
- **What names a session.**
  - The request has exactly one `Mcp-Session-Id` field, in any case of the
    name. In .NET that counts the content's headers too, which `HttpClient`
    sends with the request's; httpx has one list.
  - Its stored value, without the spaces and tabs around it, is not empty and
    is visible ASCII, 0x21 to 0x7E, as the protocol requires of a session id.
  - The value is compared exactly and never split on commas.
  - Two fields, even alike, or any other value name no session.

  The session belongs to its endpoint. Both SDKs compute it by the same
  steps, so that they agree on which URLs are one endpoint whatever their URL
  libraries keep or rewrite, except where the clients send different paths
  (see Limits):
  - the scheme and the port;
  - the host: a name in its ASCII form, in lower case; a host of one to four
    numeric parts as the IPv4 address that .NET's `Uri` reads, which takes
    octal after a leading zero and hexadecimal after `0x`; an IPv6 address in
    canonical form. An IPv6 address with a zone names no endpoint, because
    `Uri` drops the zone from its host and would join addresses that differ;
  - the path normalized as RFC 3986 section 6.2.2 says, without a trailing
    slash: an escaped unreserved character decoded, every other escape in
    upper case, every other character outside the path's set escaped as
    UTF-8, and the dot segments removed. The query does not count.

  So `/mcp/`, `/%6Dcp` and `http://127.1/mcp` are the endpoint of
  `http://127.0.0.1/mcp`, and `/other`, `/m%2Fcp`, another port or `https`
  are others.
- **Requests without a session pass.** A new `initialize`, which names no
  session, passes, so a client can open a new session. A lost call in the
  protocol without sessions names none, so its 404 stays one-shot, as before.
- **Earlier requests finish.** Eviction rejects new exchanges only. A request
  that the adapter admitted before the loss, such as an open event stream or
  a call in flight, finishes as the server answers it, and a write in it may
  commit.
- **No shared module.** The helpers live in each adapter, because adapters
  do not depend on each other (`conformance/fitness.py`). The A2A adapters
  keyed an agent by the coarser rule that these helpers first copied; they
  now compute it by these steps too
  ([ADR 0036](0036-a2a-agents-named-alike.md),
  [#44](https://github.com/yoichiozaki/perturb/issues/44)).

## Consequences

- [`conformance/mcp-wire.json`](../../conformance/mcp-wire.json) gains
  `headers`, the request's header fields in order, `url`, the absolute URL
  of the request, and `faults` with `start` for several rules. It also gains
  `then`, the requests that follow in the same transport, each with its
  method, URL or path, headers, optional JSON-RPC request, whether it was
  sent and its status; the steps run in the control arm as well as the
  treatment. Twelve new cases, 48 in all, cover:
  - the lost session refusing a retry, `tools/list` with the name in another
    case, a GET whose value has spaces and a tab around it, the DELETE, and the
    endpoint with a trailing slash;
  - another endpoint, a new `initialize`, another case of the id and a new
    session, which all pass;
  - a rule for the second call meeting the new session's first call;
  - a masked loss, which ends no session;
  - a lost call without a session, two alike fields, a value with a space,
    one of only spaces and tabs, and one with DEL, none of which ends a
    session;
  - the endpoint: escaped unreserved characters, escaped dot segments, IPv4
    in short, hexadecimal and default-port forms with a query, which are the
    same endpoint; another host, port or scheme, an escaped slash and `~`,
    which are not; IPv6 written two ways with an escape in either case; an
    IPv6 host with a zone, which names no session; and an internationalized
    name against its Punycode in capitals, with `[` against `%5b`.
- Both suites add a focused test, which runs in the treatment only. In it, a
  batch, an unregistered tool and a call with a lone surrogate in the lost
  session all get 404, and an event stream opened before the loss finishes
  with 200. The C# suite also checks a session id among the content's
  headers, and one in each list, which is two fields. The Python suite checks
  a host of 4,400 digits, which .NET's `Uri` cannot hold: it is a name, and
  reading it does not raise CPython's limit on integer conversion. The Python suite also runs the exit test with the `mcp` package's
  own client and sessions:
  - the second refund in the lost session fails with "Session terminated"
    and never reaches the server, so the ledger holds one refund;
  - the closing DELETE gets 404;
  - a new session reads `refund_status` as `refunded`.
- With the previous adapters, the two new vector cases that refuse requests
  in the lost session (36 and 37) fail in both SDKs, as do both focused tests
  and the exit test, where the second refund reaches the server and commits.
- `conformance/mutations.py` adds 19 Python controls to the `MCP` list, whose
  selection now includes the focused tests, and 15 C# controls with
  `McpWireTests`. All are caught. `Uri` already decodes unreserved escapes,
  removes dot segments and writes IPv6 canonically, so the C# copies of
  those steps have no control: a mutant of them changes nothing.
- A differential run of 120 URLs through both SDKs' session readers found
  one pair that they decide differently, and a second review found another
  kind; both are below.
- The Agent Framework hosts give the same records and transcripts as before.
  `session-lost.json` with `--sessions` on the chat API, every variant, was
  byte-identical on both hosts. Agent Framework Python opens a new session
  anyway, and only the old session's closing DELETE, which its client sends
  as it reconnects, now gets 404, which that client only logs. The .NET
  client sends nothing in a session that it holds expired.

## Limits

- **An open event stream stays open.** The adapter does not hold the
  responses that it passed before the loss, so a GET stream opened earlier
  keeps delivering what the server sends. A server that lost the session
  would close it.
- **The server keeps the session.** Only the client side is refused. The
  server's state for the session, and anything it would send on it, stays
  until the session ends on its own.
- **One transport, one arm.** The adapter remembers lost sessions for its own
  life. A host that builds a new transport or handler for the same server in
  the same arm starts with none lost.
- **A backslash.** .NET's `Uri` turns a backslash in the path into a slash,
  and httpx escapes it, so the two clients send different requests and the
  endpoint follows what each sends: `/m\cp` is `/m/cp` in .NET and
  `/m%5Ccp` in Python.
- **An escaped dot segment before a raw one.** httpx removes the raw `.` and
  `..` segments when it builds the URL and keeps `%2E` and `%2E%2E` as
  ordinary segments, while .NET's `Uri` decodes them first and then removes
  them all. The clients send different paths, and the endpoint follows what
  each sends: `/x/%2E%2E/../mcp` is `/mcp` in .NET and `/x/mcp` in Python.
  Neither adapter sees the URL as written, so neither can recover it.
- **A server's own 404 is replaced.** If the server itself answers the lost
  call 404, the adapter still answers with its own 404 and reports the loss
  applied, as before this decision, although the client would have read a
  404 anyway.
