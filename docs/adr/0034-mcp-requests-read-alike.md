# 0034 - MCP requests read alike

**Accepted for #43.** The MCP wire adapters read a request as the A2A ones do
([ADR 0031](0031-protocol-lifecycles.md), "Read alike";
[ADR 0033](0033-task-methods-agree.md), "Repeated properties"), so both SDKs
decide alike which requests are tool calls and which they can answer.
Definitions, records, `explore.json` and the public API keep their shape
([#43](https://github.com/yoichiozaki/perturb/issues/43)).

## Context

`perturb.adapters.mcp.WireTransport` read a body with `json.loads(bytes)` and
`McpWireHandler` with `JsonDocument.Parse(bytes, MaxDepth = 1024)`. Each
runtime's reader therefore decided which `tools/call` requests were observed.
With the new vectors in [`mcp-wire.json`](../../conformance/mcp-wire.json),
the previous adapters disagreed with each other on these requests:

- **Python observed, .NET did not:** a body with a UTF-8 byte-order mark or in
  UTF-16, and one with `NaN`, which `json.loads` accepts.
- **Python failed, .NET did not:** a body nested 100,000 deep. Only
  `ValueError` was caught, so `RecursionError` escaped the transport.
- **.NET failed, Python did not:**
  - a method or tool name with a lone surrogate, where `GetString` threw out of
    `SendAsync`;
  - an id that repeats a property under `replace`. .NET wrote it back with
    every repetition and the client could not read it.
  - a fixture that read arguments repeating a property. It saw every
    repetition, and a node parsed from them threw `ArgumentException`.
  - a request with a property name that is not Unicode text, wherever
    `TryGetProperty` met that name on its way to another. Python reads such
    a name as any other. The code review of this change found it, in the
    A2A handler too.

Both also observed tool calls that the answer could not write back in one of
them, such as an id with a lone surrogate or a number past the largest
double. .NET also observed an integer of more than 4,300 digits, which Python
could not read and passed unobserved. Both observed a body nested 65 to 1,024
deep.

## Decision

- **One reader.** A request is read as the A2A adapters read one:
  - a POST body as UTF-8 without a byte-order mark, any byte that is not
    UTF-8 standing for a lone surrogate (Python decodes with
    `surrogateescape`; .NET throws when it reads such a string, and the check
    of what can be written back counts that as a string that is not Unicode
    text);
  - without `NaN` or `Infinity`, nested at most 64 arrays and objects deep;
  - with the last value of a repeated property counting, in the place of its
    first.

  Any other body passes unobserved, with no event.
- **Methods.** A method that is not Unicode text names nothing and passes
  unobserved, as in A2A.
- **Names.** A property whose name is not Unicode text is no property that
  either adapter looks for, as in a Python mapping. .NET's
  `JsonElement.TryGetProperty` throws when it meets such a name on its way
  to the one it looks for. So both .NET handlers look properties up by
  enumerating the object, skipping names that do not read and keeping the
  last match, in requests and, in A2A, in the agent's answer.
- **Unwritable tool calls fail closed.** A `tools/call` request with an `id`
  and a string `name` that both SDKs could not write back ends the arm as
  Infrastructure Error, even with no fault. That means any string or
  property name that is not Unicode text, an integer of more than 4,300
  digits, or a number past the largest double, counting the values that a
  repeated property hides. This covers the id, which `replace` writes back,
  and a tool name that is not Unicode text. Such a name could only name an
  unregistered tool, which already fails closed. A2A decides unwritable
  message requests the same way.
- **The depth narrows.** 64 levels keep every id that `replace` writes back
  within each runtime's defaults, as in A2A. This narrows, for MCP, the 1.9
  decision that raised .NET's `MaxDepth` to 1,024. A tool call nested 65 to
  1,024 deep now passes unobserved in .NET, and one nested 65 deep up to the
  recursion limit in Python.
- **Fixtures read the last values.** A fixture gets the arguments with each
  repeated property's last value, in the place of its first, as Python
  always gave them. .NET rebuilds the arguments from those values before the
  fixture reads them. The A2A handler had the same gap for the message that
  its fixture gets, and closes it the same way.
- **Answers before exposures.** `session_lost` builds its 404 before it
  records the injection as applied, so a failure to build the answer leaves
  no applied injection.
- **No shared module.** The helpers repeat those of `a2a.py` and
  `A2AWireHandler.cs`, because adapters do not depend on each other
  (`conformance/fitness.py`).

## Consequences

- [`conformance/mcp-wire.json`](../../conformance/mcp-wire.json) gains the
  A2A file's `body`, the body in pieces sent byte by byte, and `echo`, a
  fixture that answers what it is given. Twenty-four new cases, 36 in all,
  cover:
  - a byte-order mark, UTF-16 and NaN;
  - 64, 65 and 100,000 deep;
  - a method, a tool name, a property name and an id that are not Unicode
    text, and a byte in a string that is not UTF-8;
  - a property name that is not Unicode text in a request that passes, in a
    notification, and in a tool call, which fails closed;
  - 4,300 and 4,301 digits, in the arguments and in the id;
  - the largest double and the next one up;
  - a repeated tool name and a repeated id under `replace`;
  - hidden `1e400` and a hidden value 65 deep;
  - a fixture that reads repeated arguments.

  [`conformance/a2a-wire.json`](../../conformance/a2a-wire.json) gains the
  `echo` case for a message and three cases with a property name that is not
  Unicode text: in a request that passes, in a message request, which fails
  closed, and in the agent's answer, which is a result. It has 54 in all. Both
  test servers read a body that they cannot parse as one without a method or
  id. The .NET servers look properties up as the handlers now do, because a
  `JsonNode` throws on such a name.
- With the previous adapters, 13 of the first 33 MCP cases fail in Python
  and 13 in .NET. The A2A `echo` case also fails in .NET. With .NET's lookup
  through `TryGetProperty` restored, the six cases with a property name that
  is not Unicode text fail in .NET.
- `conformance/mutations.py` adds an `MCP` list of 13 Python controls, run
  through the agents environment, and 12 C# controls with `McpWireTests` in
  the mutation gate. Two of the C# controls are in the A2A handler. All are
  caught. One older A2A control, which had the failed task parse the message
  raw, is dropped: the message now arrives rebuilt from the last values, so
  that mutant changes nothing.

## Limits

- The adapters still observe only `tools/call` over Streamable HTTP: not
  stdio, the HTTP with SSE transport of protocol 2024-11-05, or a JSON-RPC
  batch, which still fails closed when it calls a tool.
- The 64-deep limit applies to the whole request, so a tool whose arguments
  nest more than 61 levels cannot be faulted.
- A server's answer is not read, except by a write's commit probe.
