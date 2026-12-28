# 0036 - A2A agents named alike in both SDKs

**Accepted.** The A2A wire adapters compute an agent's endpoint by the steps
that the MCP wire adapters use for a session
([ADR 0035](0035-mcp-session-lost-stays-lost.md)), so both SDKs agree on
which URLs name one agent. Definitions, records, `explore.json` and the public
API keep their shape ([#44](https://github.com/yoichiozaki/perturb/issues/44);
[ADR 0017](0017-faults-on-a2a-traffic.md),
[ADR 0033](0033-task-methods-agree.md)).

## Context

An A2A agent is named by the URL that the host maps to an operation. The
endpoint decides two things: whether a message is an invocation at all, and
which agent a task that a fault failed belongs to, so which `GetTask`,
`CancelTask` and `SubscribeToTask` requests the adapter answers. The code
review of #39 slice D found that the MCP adapters, which had copied the A2A
rule, put different URLs into one endpoint in each SDK. The A2A adapters had
the same gap. Measured with httpx and .NET's `Uri`:

- .NET decodes an escaped unreserved character and escaped dot segments, so
  `/agents/%72efunds` and `/a/%2e%2e/agents/refunds` were the refunds agent
  there and other URLs in Python.
- .NET keeps `[` in a path, which Python escaped when it read the host's URL,
  so `/m[x]` and `/m%5Bx%5D` were one agent only in Python.
- .NET writes IPv6 canonically, drops an IPv6 zone from `Host` and reads
  `127.1`, `0x7f.0.0.1` and `2130706433` as `127.0.0.1`. Python compared each
  as written.
- .NET's `Host` keeps an internationalized name in Unicode, while httpx sends
  Punycode, so an agent written in Unicode was observed only in .NET and one
  written in Punycode only in Python.

## Decision

- **The ADR 0035 steps.** Both adapters compute the endpoint of an agent's URL
  and of a request's URL alike: the scheme and the port; the host as a name in
  its ASCII form in lower case, as the IPv4 address that .NET's `Uri` reads
  when it has one to four numeric parts (octal after a leading zero,
  hexadecimal after `0x`), or as an IPv6 address in canonical form; and the
  path normalized as RFC 3986 section 6.2.2 says, without a trailing slash.
  The query does not count. A decimal part of more than ten digits makes the
  host a name, so Python never converts thousands of digits.
- **An agent's URL is written plainly.** The constructor refuses an agent's
  URL whose host is not written in ASCII or is an IPv6 address with a zone, as
  it refuses a URL that is not absolute http or https. Python's built-in
  IDNA codec and .NET's `IdnHost` convert some names differently (`faß.de` is
  `fass.de` to the first and `xn--fa-hia.de` to the second and to httpx), and
  a zone cannot be compared, because .NET drops it from `Host`. An
  internationalized name is written in Punycode. A request whose host has a
  zone reaches no agent and passes unobserved. It also refuses an agent's URL
  that holds a space or a control character (up to 0x20, and 0x7F): .NET's
  `Uri` trims them at the ends and escapes them inside, while `urlsplit`
  keeps a trailing space and strips every tab, CR and LF, so
  `http://agents.test/refunds ` was `/refunds` in .NET and `/refunds%20` in
  Python. A client escapes them in a request.
- **No shared module.** The helpers repeat those of the MCP adapters, because
  adapters do not depend on each other (`conformance/fitness.py`).

## Consequences

- [`conformance/a2a-wire.json`](../../conformance/a2a-wire.json) gains `url`,
  the absolute URL of a case's request or a later one, and `agents`, a case's
  own agents. Five new cases, 59 in all, each fail one SDK's previous adapter:
  - an escaped `.`, `f` and `r`, a raw dot segment, capitals, the default port
    and a query name the refunds agent, while an escaped slash, `https` and
    another port do not;
  - an agent written `0x7f.1` is reached at `127.0.0.1`, `127.1`,
    `2130706433` and `0x7F.0.0.1`, but not at another address or port;
  - IPv6 written three ways is one agent, and `[::2]` another;
  - a request to an IPv6 address with a zone, a `GetTask` or a new message,
    passes unobserved;
  - an agent written in Punycode with `[` in its path is reached at the
    internationalized name with `%5b`, and asked about in Punycode in capitals.
- Both suites' agent checks refuse an internationalized host, a host in
  fullwidth letters, a zone, port 99999, a trailing space and a tab, and find `127.0.0.1` and
  `0x7f.1/%70ay` named twice. Python also accepts a host of 4,400 digits as a
  name; .NET's `Uri` does not parse it.
- A differential run of slice D's 120 URLs through both adapters, as
  request URLs and as agents' URLs, decides every pair of requests and every
  agent and request alike, except the six pairs with a backslash. Both
  constructors accept the same 113 of them.
- `conformance/mutations.py` adds 13 Python controls to `A2A` and 7 C#
  controls to `check_dotnet`, and moves the C# control on the task memory's
  key to the lookup. All are caught. As for MCP, the C# copies of the steps
  that `Uri` already performs have no control.

## Limits

- The limits of ADR 0035 apply: a backslash in the path, and an escaped dot
  segment followed by a raw one, are compared as each client sends them,
  because the clients send different paths. An agent's URL is read as
  written, so in Python an agent written `/x/%2E%2E/../a2a` is `/a2a`, while
  httpx sends a message to that URL to `/x/a2a`.
- A URL that one SDK's parser refuses, such as a host of thousands of digits
  in .NET, cannot name an agent there.
