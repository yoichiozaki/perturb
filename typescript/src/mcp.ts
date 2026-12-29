/**
 * Operations for the tools of a Model Context Protocol server, and faults on
 * the MCP traffic of a client that reaches its server over Streamable HTTP.
 *
 * An MCP server states in each tool's annotations whether the tool changes its
 * environment: readOnlyHint true says that it does not, and the protocol
 * assumes that a tool without that hint may. operations() turns a server's
 * tool list into the operations a scenario registers, so that a host does not
 * restate them. wireFetch() wraps the fetch of an MCP client and observes the
 * tool calls on its HTTP traffic, so that the client's own transport, session
 * and error handling run. This is the port of the Python perturb.adapters.mcp
 * and the .NET McpTools and McpWireHandler; conformance/mcp-tools.json and
 * conformance/mcp-wire.json pin them for all three. It needs no MCP package.
 */
import { domainToASCII } from "node:url";
import { isDeepStrictEqual } from "node:util";

import {
  ExperimentStopped,
  Injected,
  Port,
  Receipt,
  Session,
  carried,
  carrying,
  phased,
  type FaultContext,
  type Intervention,
} from "./engine.js";
import { ValidationError, label, type Capability } from "./model.js";

/** The fetch function a client calls: the global one, or any with its signature. */
export type Fetch = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

/** What a write's commit probe observes, before and after the call. */
export type Probe = () => unknown;

/** A read's fixture: the answer for a replace fault's label and the call's arguments. */
export type Fixture = (label: string, args: Record<string, unknown>) => unknown;

/**
 * The operations for tools, after those in registered: read for a tool
 * annotated readOnlyHint true and write for any other.
 *
 * tools is a tools/list result or its list of tools. A result with a
 * nextCursor is one page of several and is refused; pass every page's tools.
 * Each tool's name must be an operation name, a letter followed by up to 63
 * letters, digits, _, . or -, and appear once. A tool that registered names as
 * a call stays one, as for a write whose effect the host cannot observe; one
 * that it names as the other of read and write is refused, because the host
 * and the server disagree about whether it writes.
 */
export function operations(
  tools: unknown,
  registered: Readonly<Record<string, Capability>> = {},
): Record<string, Capability> {
  const found = new Map<string, Capability>();
  listed(tools).forEach((tool, n) => {
    const [name, hint] = described(tool, n + 1);
    if (found.has(name)) throw new ValidationError(`MCP tool '${name}' is listed twice`);
    found.set(name, hint === true ? "read" : "write");
  });
  const merged: Record<string, Capability> = { ...registered };
  for (const [name, capability] of found) {
    const known = Object.hasOwn(merged, name) ? merged[name] : undefined;
    if (known === "call") continue;
    if (known !== undefined && known !== capability) {
      throw new ValidationError(
        `'${name}' is registered as a ${known}, but the server annotates it as a ${capability}`,
      );
    }
    merged[name] = capability;
  }
  return merged;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function listed(tools: unknown): unknown[] {
  let cursor: unknown = null;
  let items: unknown = tools;
  if (isRecord(tools)) {
    cursor = tools["nextCursor"];
    items = tools["tools"];
  }
  if (cursor !== undefined && cursor !== null) {
    throw new ValidationError("A tools/list result with nextCursor is one page of several");
  }
  if (!Array.isArray(items)) {
    throw new ValidationError("Expected a tools/list result or a list of MCP tools");
  }
  return items as unknown[];
}

function described(tool: unknown, n: number): [string, boolean | null] {
  const fields = isRecord(tool) ? tool : {};
  const annotations = fields["annotations"];
  if (annotations !== undefined && annotations !== null && !isRecord(annotations)) {
    throw new ValidationError(`MCP tool ${n} has annotations that are not an object`);
  }
  const hint = annotations === undefined || annotations === null ? null : annotations["readOnlyHint"];
  let name: string;
  try {
    name = label(fields["name"]);
  } catch {
    throw new ValidationError(
      `MCP tool ${n} needs a name that is an operation name: a letter, then up ` +
        "to 63 letters, digits, '_', '.' or '-'",
    );
  }
  if (hint !== undefined && hint !== null && typeof hint !== "boolean") {
    throw new ValidationError(`MCP tool '${name}' has a readOnlyHint that is not a boolean`);
  }
  return [name, hint === undefined ? null : hint];
}

// A session belongs to its endpoint. The three SDKs compute the endpoint by the
// same steps, so that they agree on which URLs are one endpoint whatever their
// URL libraries keep or rewrite.
const UNRESERVED = new Set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~");
const PATH_CHARACTERS = new Set([...UNRESERVED, ..."!$&'()*+,;=:@/"]);
const HEX = /^[0-9a-fA-F]{2}$/;
const IPV4_PART: Readonly<Record<8 | 10 | 16, RegExp>> = { 16: /^[0-9a-f]+$/, 8: /^[0-7]+$/, 10: /^[0-9]+$/ };

/** RFC 3986 section 5.2.4 dot-segment removal. */
function withoutDots(path: string): string {
  let input = path;
  const out: string[] = [];
  while (input) {
    if (input.startsWith("../")) input = input.slice(3);
    else if (input.startsWith("./")) input = input.slice(2);
    else if (input.startsWith("/./")) input = "/" + input.slice(3);
    else if (input === "/.") input = "/";
    else if (input.startsWith("/../")) {
      input = "/" + input.slice(4);
      out.pop();
    } else if (input === "/..") {
      input = "/";
      out.pop();
    } else if (input === "." || input === "..") input = "";
    else {
      const end = input.startsWith("/") ? input.indexOf("/", 1) : input.indexOf("/");
      if (end === -1) {
        out.push(input);
        input = "";
      } else {
        out.push(input.slice(0, end));
        input = input.slice(end);
      }
    }
  }
  return out.join("");
}

/** A code point as UTF-8, a lone surrogate as the three bytes that encode its value. */
function utf8(point: number): number[] {
  if (point < 0x80) return [point];
  if (point < 0x800) return [0xc0 | (point >> 6), 0x80 | (point & 0x3f)];
  if (point < 0x10000) return [0xe0 | (point >> 12), 0x80 | ((point >> 6) & 0x3f), 0x80 | (point & 0x3f)];
  return [
    0xf0 | (point >> 18),
    0x80 | ((point >> 12) & 0x3f),
    0x80 | ((point >> 6) & 0x3f),
    0x80 | (point & 0x3f),
  ];
}

/**
 * A path normalized as RFC 3986 section 6.2.2 says: an escape of an
 * unreserved character decoded and every other escape in upper case, every
 * other character outside the path's set escaped as UTF-8, and the dot
 * segments removed; then without a trailing slash.
 */
function normalized(path: string): string {
  const points = Array.from(path);
  let out = "";
  let i = 0;
  while (i < points.length) {
    const c = points[i] as string;
    const pair = points.slice(i + 1, i + 3).join("");
    if (c === "%" && i + 2 < points.length && HEX.test(pair)) {
      const byte = String.fromCharCode(parseInt(pair, 16));
      out += UNRESERVED.has(byte) ? byte : `%${pair.toUpperCase()}`;
      i += 3;
      continue;
    }
    if (PATH_CHARACTERS.has(c)) out += c;
    else {
      for (const byte of utf8(c.codePointAt(0) as number)) {
        out += `%${byte.toString(16).toUpperCase().padStart(2, "0")}`;
      }
    }
    i += 1;
  }
  return withoutDots(out).replace(/\/+$/, "");
}

/**
 * The dotted address that a host of one to four parts denotes, read as .NET's
 * Uri reads it: each part decimal, octal after a leading zero or hexadecimal
 * after 0x, every part but the last at most 255 and the last filling the bytes
 * that remain; otherwise null, for a name.
 */
function ipv4(host: string): string | null {
  const pieces = host.split(".");
  if (pieces.length > 4) return null;
  const numbers: number[] = [];
  for (const piece of pieces) {
    let digits: string;
    let base: 8 | 10 | 16;
    if (piece.startsWith("0x")) [digits, base] = [piece.slice(2), 16];
    else if (piece.length > 1 && piece.startsWith("0")) [digits, base] = [piece.slice(1), 8];
    else [digits, base] = [piece, 10];
    // More than 10 decimal digits exceed any address.
    if (!IPV4_PART[base].test(digits) || (base === 10 && digits.length > 10)) return null;
    numbers.push(Number(BigInt(`${base === 16 ? "0x" : base === 8 ? "0o" : ""}${digits}`)));
  }
  const last = numbers.pop() as number;
  if (numbers.some((n) => n > 255) || last >= 256 ** (4 - numbers.length)) return null;
  const value = numbers.reduce((sum, n, i) => sum + n * 256 ** (3 - i), last);
  return [value >>> 24, (value >>> 16) & 255, (value >>> 8) & 255, value & 255].join(".");
}

/** The four bytes of an address that Python's IPv4Address reads: four decimal parts, without leading zeros. */
function octets(text: string): number[] | null {
  const parts = text.split(".");
  if (parts.length !== 4) return null;
  const bytes = parts.map((part) => (/^(0|[1-9][0-9]{0,2})$/.test(part) ? Number(part) : 256));
  return bytes.every((byte) => byte <= 255) ? bytes : null;
}

/** The eight groups of an IPv6 address without a zone, as Python's IPv6Address reads it; otherwise null. */
function hextets(text: string): number[] | null {
  const parts = text.split(":");
  if (parts.length < 3) return null;
  if ((parts[parts.length - 1] as string).includes(".")) {
    const tail = octets(parts.pop() as string);
    if (tail === null) return null;
    const [a, b, c, d] = tail as [number, number, number, number];
    parts.push(((a << 8) | b).toString(16), ((c << 8) | d).toString(16));
  }
  if (parts.length > 9) return null;
  // The empty part between the ends marks "::", which stands for the groups that are missing.
  let skip = -1;
  for (let i = 1; i < parts.length - 1; i += 1) {
    if (parts[i] !== "") continue;
    if (skip !== -1) return null;
    skip = i;
  }
  let high = parts.length;
  let low = 0;
  if (skip !== -1) {
    [high, low] = [skip, parts.length - skip - 1];
    if (parts[0] === "" && --high > 0) return null;
    if (parts[parts.length - 1] === "" && --low > 0) return null;
  }
  const missing = 8 - high - low;
  if (skip === -1 ? missing !== 0 : missing < 1) return null;
  const groups = [...parts.slice(0, high), ...Array<string>(missing).fill("0"), ...parts.slice(parts.length - low)];
  return groups.every((group) => /^[0-9a-fA-F]{1,4}$/.test(group)) ? groups.map((group) => parseInt(group, 16)) : null;
}

/**
 * An IPv6 address as Python's ipaddress writes it: an IPv4-mapped address with
 * its dotted tail, any other with the longest run of two or more zero groups,
 * the first of equal runs, written "::".
 */
function canonical(groups: readonly number[]): string {
  const [g6, g7] = [groups[6] as number, groups[7] as number];
  if (groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff) {
    return `::ffff:${g6 >> 8}.${g6 & 255}.${g7 >> 8}.${g7 & 255}`;
  }
  let [start, length] = [-1, 0];
  for (let i = 0, run = 0; i < 8; i += 1) {
    run = groups[i] === 0 ? run + 1 : 0;
    if (run > length) [start, length] = [i - run + 1, run];
  }
  const words = groups.map((g) => g.toString(16));
  if (length < 2) return words.join(":");
  return `${words.slice(0, start).join(":")}::${words.slice(start + length).join(":")}`;
}

/**
 * Whether urlsplit accepts host in brackets: an IPvFuture literal, or an IPv6
 * address, with a zone or without, that is not an IPv4 address.
 */
function bracketable(host: string): boolean {
  if (host.startsWith("v")) return /^v[a-fA-F0-9]+\.[^\n]+$/.test(host);
  if (octets(host) !== null) return false;
  const [address, zoned, zone] = partition(host, "%");
  return !(zoned && (zone === "" || zone.includes("%"))) && hextets(address) !== null;
}

/** text before and after the first sep, and whether sep occurs, as Python's str.partition. */
function partition(text: string, sep: string): [string, boolean, string] {
  const at = text.indexOf(sep);
  return at === -1 ? [text, false, ""] : [text.slice(0, at), true, text.slice(at + sep.length)];
}

const ASCII = /^[\u0000-\u007f]*$/;

interface Split {
  readonly scheme: string;
  readonly netloc: string;
  readonly path: string;
}

/** A URL's scheme, authority and path, as Python 3.12's urlsplit reads them; null where it raises. */
function split(url: string): Split | null {
  let rest = url.replace(/^[\u0000-\u0020]+/, "").replace(/[\t\r\n]/g, "");
  let scheme = "";
  const colon = rest.indexOf(":");
  if (colon > 0 && /^[A-Za-z][A-Za-z0-9+.-]*$/.test(rest.slice(0, colon))) {
    scheme = rest.slice(0, colon).toLowerCase();
    rest = rest.slice(colon + 1);
  }
  let netloc = "";
  if (rest.startsWith("//")) {
    const end = rest.slice(2).search(/[/?#]/);
    [netloc, rest] = end === -1 ? [rest.slice(2), ""] : [rest.slice(2, end + 2), rest.slice(end + 2)];
    if (netloc.includes("[") !== netloc.includes("]")) return null;
    if (!ASCII.test(netloc)) {
      // A character that NFKC turns into a delimiter, as IDNA would.
      const plain = netloc.replace(/[@:#?]/g, "");
      const normal = plain.normalize("NFKC");
      if (normal !== plain && /[/?#@:]/.test(normal)) return null;
    }
  }
  return { scheme, netloc, path: partition(partition(rest, "#")[0], "?")[0] };
}

/**
 * An endpoint as its scheme, host, port and normalized path, or null for a URL
 * that is not absolute http or https or whose host is an IPv6 address with a
 * zone. The host is the ASCII name in lower case, the dotted IPv4 address or
 * the canonical IPv6 address in brackets. The steps are Python's on the URL
 * that httpx sends, which has already written a name in its ASCII form; a
 * fetch gets the URL as the caller wrote it, so a name outside ASCII is
 * converted here.
 */
function endpoint(url: string): string | null {
  const parts = split(url);
  if (parts === null || (parts.scheme !== "http" && parts.scheme !== "https")) return null;
  const info = parts.netloc.slice(parts.netloc.lastIndexOf("@") + 1);
  const [before, open, inside] = partition(info, "[");
  let raw: string;
  let port: string;
  if (open) {
    const [name, , after] = partition(inside, "]");
    // urlsplit refuses anything before the bracket or between it and the port.
    if (before !== "" || (after !== "" && !after.startsWith(":"))) return null;
    [raw, port] = [name, after.slice(1)];
  } else {
    [raw, , port] = partition(info, ":");
  }
  if (parts.netloc.includes("[") && !bracketable(raw)) return null;
  if (raw === "") return null;
  const [name, zoned, zone] = partition(raw, "%");
  let host = zoned ? `${name.toLowerCase()}%${zone}` : name.toLowerCase();
  if (host.includes(":")) {
    if (zoned) return null;
    const groups = hextets(host);
    if (groups === null) return null;
    host = `[${canonical(groups)}]`;
  } else {
    if (!ASCII.test(host)) host = domainToASCII(host);
    if (host === "") return null;
    host = ipv4(host) ?? host;
  }
  let number = parts.scheme === "https" ? 443 : 80;
  if (port !== "") {
    if (!/^[0-9]+$/.test(port) || Number(port) > 65535) return null;
    number = Number(port);
  }
  return JSON.stringify([parts.scheme, host, number, normalized(parts.path)]);
}

/**
 * The endpoint and session that a request names: an Mcp-Session-Id field
 * whose value, without the spaces and tabs around it that Headers drops, is
 * visible ASCII, as the protocol requires of a session id. fetch sends one
 * field, joining repeated ones with a comma and a space, so two fields, even
 * alike, or any other value name no session.
 */
function named(headers: Headers, url: string): string | null {
  const value = headers.get("mcp-session-id");
  if (!value || !/^[\u0021-\u007e]+$/.test(value)) return null;
  const at = endpoint(url);
  return at === null ? null : JSON.stringify([at, value]);
}
// The tool call in flight. The session_lost handler marks it with the
// injection's attempt and rule, and the adapter answers it after the server
// has run it.
class Calling {
  lost: readonly [number, number] | null = null;

  constructor(readonly operation: string) {}
}

async function lose(context: FaultContext): Promise<"continue" | "fail"> {
  const call = carried();
  if (!(call instanceof Calling) || call.operation !== context.fault.operation) {
    throw new Error(
      "Fault kind 'session_lost' acts on an MCP tool call over HTTP, so " +
        `'${context.fault.operation}' must be a tool called through a wireFetch`,
    );
  }
  call.lost = [context.attempt, context.rule];
  return "continue";
}

/** Pass to run(..., { interventions }), with any others, to enable session_lost. */
export const INTERVENTIONS: Readonly<Record<string, Intervention>> = Object.freeze({
  session_lost: phased("dispatch", lose),
});

const OFFERS: ReadonlySet<string> = new Set(Object.keys(INTERVENTIONS));

export interface WireFetchOptions {
  /** A commit probe for every registered write. */
  readonly commits?: Readonly<Record<string, Probe>>;
  /** A fixture for reads whose replace answer should look like the server's. */
  readonly fixtures?: Readonly<Record<string, Fixture>>;
  /** The agent each call belongs to; "agent" by default. */
  readonly agent?: string;
}

/**
 * Wrap inner, the fetch of an MCP Streamable HTTP client, for one arm: every
 * tools/call request it sends becomes an invocation of the tool's operation.
 * Give the result to the client's transport, as its fetch option.
 *
 * The operation is the tool's name, registered with a commit probe for every
 * write and fixtures only for reads. A call to an unregistered tool, or in a
 * JSON-RPC batch, ends the arm as Infrastructure Error. Every other request,
 * response and stream passes unobserved. A tool call's response is read whole
 * before it is returned, so a write's commit probe runs after the server has
 * answered.
 *
 * A request is read as the other SDKs read it: a POST whose body is UTF-8
 * without a byte order mark, any byte that is not UTF-8 standing for a lone
 * surrogate, JSON without NaN or Infinity, nested at most 64 arrays and objects
 * deep, the last value of a repeated property counting in the place of its
 * first, as a fixture also gets the arguments. Any other body passes
 * unobserved. A tool call that the SDKs could not write back, one with a
 * string that is not Unicode text, an integer of more than 4300 digits or a
 * number past the largest double, counting the values that a repeated
 * property hides, ends the arm as Infrastructure Error too. A fixture gets an
 * integer beyond 2^53 as JSON.rawJSON, so that it writes back exactly.
 *
 * fail, and any custom kind that fails, does not send the request and
 * answers 500. timeout does not send it and rejects with the DOMException
 * named TimeoutError. response_loss sends it and, after the write commits,
 * rejects with the TypeError of a connection that closed before the
 * response. delay waits and then sends it. replace does not send it and
 * answers with a tool result: a fixture's answer that is an object is the
 * CallToolResult itself; any other answer, or the fault's label without a
 * fixture, is its single text content, a string as it is and other values as
 * compact JSON; under protocol version 2026-07-28 or later the result also
 * states resultType complete. session_lost, enabled by INTERVENTIONS, sends
 * the request, so the server runs the call, and answers 404, as a server
 * answers a session it no longer knows. When the request named a session, the
 * session stays lost once the 404 is recorded applied: every later request
 * with that id to the same endpoint, whatever its method, is answered 404
 * without being read, sent or recorded. An event stream that the client
 * opened before stays open.
 */
export function wireFetch(session: Session, inner: Fetch, options: WireFetchOptions = {}): Fetch {
  if (!(session instanceof Session)) throw new TypeError("wireFetch needs the arm's Session");
  const commits = new Map(Object.entries(options.commits ?? {}));
  const fixtures = new Map(Object.entries(options.fixtures ?? {}));
  const missing = [...session.operations]
    .filter(([name, kind]) => kind === "write" && !commits.has(name))
    .map(([name]) => name)
    .sort();
  if (missing.length > 0) throw new ValidationError(`Provide a commit probe for ${missing.join(", ")}`);
  for (const name of [...fixtures.keys()].sort()) {
    const kind = session.operations.get(name);
    if (kind !== "read") {
      const state = kind === undefined ? "is not registered" : `is a ${kind}`;
      throw new ValidationError(`A fixture needs a read operation; '${name}' ${state}`);
    }
  }
  if (typeof inner !== "function") throw new TypeError("Pass the fetch that reaches the MCP server");
  const wire = new Wire(session, inner, commits, fixtures, label(options.agent ?? "agent"));
  return (input, init) => wire.send(input, init);
}

class Wire {
  private readonly port: Port;
  // The sessions that session_lost ended, by endpoint and id.
  private readonly lost = new Set<string>();

  constructor(
    private readonly session: Session,
    private readonly inner: Fetch,
    private readonly commits: ReadonlyMap<string, Probe>,
    private readonly fixtures: ReadonlyMap<string, Fixture>,
    private readonly agent: string,
  ) {
    this.port = new Port(session);
  }

  async send(input: string | URL | Request, init: RequestInit | undefined): Promise<Response> {
    const request = input instanceof Request ? input : null;
    const headers = new Headers(init?.headers ?? request?.headers);
    const url = request !== null ? request.url : String(input);
    const session = named(headers, url);
    if (session !== null && this.lost.has(session)) {
      // A session that a fault ended stays lost: the request is not read,
      // sent or recorded.
      return new Response(null, { status: 404 });
    }
    const method = (init?.method ?? request?.method ?? "GET").toUpperCase();
    let body: Uint8Array | null = null;
    if (method === "POST") [body, init] = await read(input, init);
    const call = body === null ? null : toolCall(body);
    if (call === null) return this.inner(input, init);
    if (call === "batch") {
      throw this.port.defect(new Error("A JSON-RPC batch that calls a tool is not supported"));
    }
    if (call === "unwritable") {
      throw this.port.defect(
        new Error(
          "An MCP tool call must hold only Unicode text, integers of at most 4300 digits " +
            "and finite numbers, which the SDKs can write back; this one does not",
        ),
      );
    }
    const [id, name, args] = call;
    const capability = this.session.operations.get(name);
    if (capability === undefined) {
      throw this.port.defect(new Error(`Register MCP tool '${name}' with the Perturb scenario`));
    }
    const calling = new Calling(name);
    let response: Response;
    try {
      response = await carrying(calling, () => this.dispatch(input, init, headers, id, name, capability, args));
    } catch (error) {
      // A later rule or the exchange ended the call before the 404. A stop or
      // the caller's abort leaves the effect unknown.
      if (calling.lost !== null && !(error instanceof ExperimentStopped) && !aborted(input, init)) {
        this.port.expose(calling.lost[0], calling.lost[1], false);
      }
      if (error instanceof Injected) return injected(error.kind);
      throw error;
    }
    if (calling.lost !== null) {
      // The answer is built before the injection is recorded applied, and the
      // session is lost from then on.
      const gone = new Response(null, { status: 404 });
      this.port.expose(calling.lost[0], calling.lost[1], true);
      if (session !== null) this.lost.add(session);
      return gone;
    }
    return response;
  }

  private dispatch(
    input: string | URL | Request,
    init: RequestInit | undefined,
    headers: Headers,
    id: unknown,
    name: string,
    capability: Capability,
    args: Record<string, unknown>,
  ): Promise<Response> {
    const send = async (): Promise<Response> => whole(await this.inner(input, init));
    // The request's own signal: an aborted request is neither sent nor answered by an injection (#48).
    const options = {
      agent: this.agent,
      offers: OFFERS,
      signal: init?.signal ?? (input instanceof Request ? input.signal : null),
    };
    if (capability === "write") {
      const probe = this.commits.get(name) as Probe;
      return this.port.write(
        name,
        async () => {
          const before = await this.observe(probe);
          let response: Response;
          try {
            response = await send();
          } catch (error) {
            if (error instanceof ExperimentStopped || !(error instanceof Error) || aborted(input, init)) throw error;
            return Receipt.failed<Response>(error, await this.settled(probe, before));
          }
          return new Receipt(response, !isDeepStrictEqual(await this.observe(probe), before));
        },
        options,
      );
    }
    if (capability === "read") {
      const fixture = this.fixtures.get(name);
      const replacement = (fault: string): Response =>
        answer(headers, id, fixture === undefined ? fault : fixture(fault, args));
      return this.port.read(name, send, { ...options, replacement }) as Promise<Response>;
    }
    return this.port.call(name, send, options);
  }

  private async observe(probe: Probe): Promise<unknown> {
    try {
      return await probe();
    } catch (error) {
      if (error instanceof ExperimentStopped) throw error;
      throw this.port.defect(error);
    }
  }

  /** Whether a write whose request threw changed state, or null when the probe cannot tell. */
  private async settled(probe: Probe, before: unknown): Promise<boolean | null> {
    try {
      return !isDeepStrictEqual(await probe(), before);
    } catch (error) {
      if (error instanceof ExperimentStopped) throw error;
      return null;
    }
  }
}

/** Whether the request's own signal aborted it. */
function aborted(input: string | URL | Request, init: RequestInit | undefined): boolean {
  const signal = init?.signal ?? (input instanceof Request ? input.signal : null);
  return signal?.aborted === true;
}

/** The bytes of a request's body, and the init that sends the same body again. */
async function read(
  input: string | URL | Request,
  init: RequestInit | undefined,
): Promise<[Uint8Array, RequestInit | undefined]> {
  const body = init?.body;
  if (body === undefined || body === null) {
    if (input instanceof Request) return [new Uint8Array(await input.clone().arrayBuffer()), init];
    return [new Uint8Array(), init];
  }
  if (body instanceof ReadableStream) {
    const [mine, theirs] = body.tee();
    const bytes = new Uint8Array(await new Response(mine).arrayBuffer());
    return [bytes, { ...init, body: theirs, duplex: "half" } as RequestInit];
  }
  return [new Uint8Array(await new Response(body).arrayBuffer()), init];
}

// The statuses whose response has no body, of those a Response can have.
const BODILESS: ReadonlySet<number> = new Set([204, 205, 304]);
const DROPPED: ReadonlySet<string> = new Set(["content-length", "content-encoding", "transfer-encoding"]);

/** The response, read whole and readable again by the client. */
async function whole(response: Response): Promise<Response> {
  const body = new Uint8Array(await response.arrayBuffer());
  // The body is decoded and complete.
  const headers = new Headers();
  for (const [name, value] of response.headers) {
    if (!DROPPED.has(name)) headers.append(name, value);
  }
  return new Response(BODILESS.has(response.status) ? null : body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function injected(kind: string): Response {
  if (kind === "timeout") throw new DOMException("Perturb injected a read timeout", "TimeoutError");
  if (kind === "response_loss") {
    throw new TypeError("Perturb injected response_loss: the connection closed before the response");
  }
  return new Response(`Perturb injected ${kind}`, { status: 500 });
}

// The first protocol version whose results state their type.
const RESULT_TYPES = "2026-07-28";

function answer(headers: Headers, id: unknown, value: unknown): Response {
  const result: Record<string, unknown> = isRecord(value)
    ? { ...value }
    : { content: [{ type: "text", text: typeof value === "string" ? value : compact(value) }] };
  if ((headers.get("mcp-protocol-version") ?? "") >= RESULT_TYPES && !Object.hasOwn(result, "resultType")) {
    result["resultType"] = "complete";
  }
  // An integer that a fixture returns as a bigint is written exactly.
  const body = JSON.stringify({ jsonrpc: "2.0", id, result }, (_, item: unknown) =>
    typeof item === "bigint" ? SOURCE.rawJSON(item.toString()) : item,
  );
  return new Response(body, { status: 200, headers: { "content-type": "application/json" } });
}

/**
 * value as Python's json.dumps(value, separators=(",", ":")) writes it, in
 * ASCII: a number that is a safe integer as an integer and any other as
 * Python writes a float.
 */
function compact(value: unknown): string {
  if (value === null || value === undefined) return "null";
  if (typeof value === "boolean") return String(value);
  if (typeof value === "number") return Number.isSafeInteger(value) ? String(value) : float(value);
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "string") return quoted(value);
  if (SOURCE.isRawJSON(value)) return (value as { rawJSON: string }).rawJSON;
  if (Array.isArray(value)) return `[${value.map(compact).join(",")}]`;
  return `{${Object.entries(value as object)
    .map(([key, item]) => `${quoted(key)}:${compact(item)}`)
    .join(",")}}`;
}

function quoted(text: string): string {
  let out = '"';
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i] as string;
    const code = text.charCodeAt(i);
    if (ch === '"') out += '\\"';
    else if (ch === "\\") out += "\\\\";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (ch === "\b") out += "\\b";
    else if (ch === "\f") out += "\\f";
    else if (code >= 0x20 && code <= 0x7e) out += ch;
    else out += `\\u${code.toString(16).padStart(4, "0")}`;
  }
  return `${out}"`;
}

/** A double as Python's repr writes it, NaN and the infinities as its json writes them. */
function float(x: number): string {
  if (Number.isNaN(x)) return "NaN";
  if (!Number.isFinite(x)) return x > 0 ? "Infinity" : "-Infinity";
  const [mantissa, power] = x.toExponential().split("e") as [string, string];
  const sign = mantissa.startsWith("-") ? "-" : "";
  const digits = mantissa.replace("-", "").replace(".", "");
  const exponent = Number(power);
  if (exponent < -4 || exponent >= 16) {
    const fraction = digits.length > 1 ? `.${digits.slice(1)}` : "";
    const scale = `${exponent < 0 ? "-" : "+"}${String(Math.abs(exponent)).padStart(2, "0")}`;
    return `${sign}${digits[0]}${fraction}e${scale}`;
  }
  if (exponent < 0) return `${sign}0.${"0".repeat(-exponent - 1)}${digits}`;
  const whole = digits.slice(0, exponent + 1).padEnd(exponent + 1, "0");
  return `${sign}${whole}.${digits.slice(exponent + 1) || "0"}`;
}
type ToolCall = readonly [unknown, string, Record<string, unknown>];

/** The id, tool name and arguments of a tools/call request, or what else it is. */
function toolCall(bytes: Uint8Array): ToolCall | "batch" | "unwritable" | null {
  const read = readJson(bytes);
  if (read === null) return null;
  const [message, writable] = read;
  if (Array.isArray(message)) return message.some((m) => method(m) === "tools/call") ? "batch" : null;
  if (!isObject(message) || method(message) !== "tools/call") return null;
  const params = message["params"];
  const name = isObject(params) ? params["name"] : undefined;
  if (!Object.hasOwn(message, "id") || typeof name !== "string") return null;
  if (!writable) return "unwritable";
  const args = (params as JsonObject)["arguments"];
  return [message["id"], name, isObject(args) ? { ...args } : {}];
}

function method(message: unknown): string | null {
  const value = isObject(message) ? message["method"] : undefined;
  return typeof value === "string" ? value : null;
}

// A request nested deeper than this is not read, in any SDK, as in the A2A adapter.
const DEPTH = 64;
// CPython writes no integer of more than this many digits by default.
const DIGITS = 4300;

type JsonObject = Record<string, unknown>;

const SOURCE = JSON as unknown as {
  rawJSON(text: string): unknown;
  isRawJSON(value: unknown): boolean;
};

/** A number that Python reads but cannot write back. */
const UNWRITABLE: unique symbol = Symbol("unwritable");

function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value) && !SOURCE.isRawJSON(value);
}

/**
 * Bytes as Python's UTF-8 decoder reads them with surrogateescape: each byte
 * that does not begin a valid sequence stands for the lone surrogate U+DC00
 * plus its value.
 */
function decode(bytes: Uint8Array): string {
  let out = "";
  let i = 0;
  while (i < bytes.length) {
    const b = bytes[i] as number;
    let point = -1;
    let size = 1;
    if (b < 0x80) point = b;
    else if (b >= 0xc2 && b <= 0xdf) {
      const c = bytes[i + 1];
      if (c !== undefined && c >= 0x80 && c <= 0xbf) [point, size] = [((b & 0x1f) << 6) | (c & 0x3f), 2];
    } else if (b >= 0xe0 && b <= 0xef) {
      const c = bytes[i + 1];
      const d = bytes[i + 2];
      const low = b === 0xe0 ? 0xa0 : 0x80;
      const high = b === 0xed ? 0x9f : 0xbf;
      if (c !== undefined && d !== undefined && c >= low && c <= high && d >= 0x80 && d <= 0xbf) {
        [point, size] = [((b & 0x0f) << 12) | ((c & 0x3f) << 6) | (d & 0x3f), 3];
      }
    } else if (b >= 0xf0 && b <= 0xf4) {
      const c = bytes[i + 1];
      const d = bytes[i + 2];
      const e = bytes[i + 3];
      const low = b === 0xf0 ? 0x90 : 0x80;
      const high = b === 0xf4 ? 0x8f : 0xbf;
      if (
        c !== undefined &&
        d !== undefined &&
        e !== undefined &&
        c >= low &&
        c <= high &&
        d >= 0x80 &&
        d <= 0xbf &&
        e >= 0x80 &&
        e <= 0xbf
      ) {
        [point, size] = [((b & 0x07) << 18) | ((c & 0x3f) << 12) | ((d & 0x3f) << 6) | (e & 0x3f), 4];
      }
    }
    out += point === -1 ? String.fromCharCode(0xdc00 + b) : String.fromCodePoint(point);
    i += size;
  }
  return out;
}

class Unreadable extends Error {}

const NUMBER = /(-?(?:0|[1-9][0-9]*))(\.[0-9]+)?([eE][-+]?[0-9]+)?/y;
const ESCAPES: Readonly<Record<string, string>> = {
  '"': '"',
  "\\": "\\",
  "/": "/",
  b: "\b",
  f: "\f",
  n: "\n",
  r: "\r",
  t: "\t",
};

/**
 * A request's JSON as Python's json.loads reads the decoded text, and whether
 * every value, the ones a repeated property hides included, can be written
 * back; null for text that is not JSON or nests deeper than DEPTH.
 */
function readJson(bytes: Uint8Array): [unknown, boolean] | null {
  const reader = new Reader(decode(bytes));
  try {
    const value = reader.value(1);
    reader.space();
    if (reader.at < reader.text.length) return null;
    return [value, reader.writable];
  } catch (error) {
    if (error instanceof Unreadable) return null;
    throw error;
  }
}

class Reader {
  at = 0;
  writable = true;

  constructor(readonly text: string) {}

  space(): void {
    while (this.at < this.text.length && " \t\n\r".includes(this.text[this.at] as string)) this.at += 1;
  }

  value(level: number): unknown {
    this.space();
    const c = this.text[this.at];
    if (c === "{") return this.object(level);
    if (c === "[") return this.array(level);
    if (c === '"') return this.string();
    if (this.text.startsWith("true", this.at)) return this.literal(4, true);
    if (this.text.startsWith("false", this.at)) return this.literal(5, false);
    if (this.text.startsWith("null", this.at)) return this.literal(4, null);
    return this.number();
  }

  private literal(size: number, value: unknown): unknown {
    this.at += size;
    return value;
  }

  private object(level: number): JsonObject {
    if (level > DEPTH) throw new Unreadable();
    this.at += 1;
    const found: JsonObject = Object.create(null) as JsonObject;
    this.space();
    if (this.text[this.at] === "}") {
      this.at += 1;
      return found;
    }
    for (;;) {
      this.space();
      if (this.text[this.at] !== '"') throw new Unreadable();
      const key = this.string();
      this.space();
      if (this.text[this.at] !== ":") throw new Unreadable();
      this.at += 1;
      // A repeated property keeps its first place and its last value.
      found[key] = this.value(level + 1);
      this.space();
      const next = this.text[this.at];
      this.at += 1;
      if (next === "}") return found;
      if (next !== ",") throw new Unreadable();
    }
  }

  private array(level: number): unknown[] {
    if (level > DEPTH) throw new Unreadable();
    this.at += 1;
    const items: unknown[] = [];
    this.space();
    if (this.text[this.at] === "]") {
      this.at += 1;
      return items;
    }
    for (;;) {
      items.push(this.value(level + 1));
      this.space();
      const next = this.text[this.at];
      this.at += 1;
      if (next === "]") return items;
      if (next !== ",") throw new Unreadable();
    }
  }

  /** A string as Python reads it: a \\u escape of a high surrogate joins only a \\u escape of a low one. */
  private string(): string {
    this.at += 1;
    let out = "";
    for (;;) {
      const c = this.text[this.at];
      if (c === undefined) throw new Unreadable();
      const code = c.charCodeAt(0);
      if (c === '"') {
        this.at += 1;
        return out;
      }
      if (code < 0x20) throw new Unreadable();
      if (c !== "\\") {
        // A high surrogate begins a character beyond the BMP, as the decoder
        // writes it; a low one alone stands for a byte that is not UTF-8.
        const size = code >= 0xd800 && code <= 0xdbff ? 2 : 1;
        if (size === 1 && code >= 0xdc00 && code <= 0xdfff) this.writable = false;
        out += this.text.slice(this.at, this.at + size);
        this.at += size;
        continue;
      }
      const escape = this.text[this.at + 1];
      this.at += 2;
      if (escape !== undefined && Object.hasOwn(ESCAPES, escape)) {
        out += ESCAPES[escape];
        continue;
      }
      if (escape !== "u") throw new Unreadable();
      const unit = this.hex();
      if (unit >= 0xd800 && unit <= 0xdbff && this.text.startsWith("\\u", this.at)) {
        const at = this.at;
        this.at += 2;
        const low = this.hex();
        if (low >= 0xdc00 && low <= 0xdfff) {
          out += String.fromCharCode(unit, low);
          continue;
        }
        this.at = at;
      }
      if (unit >= 0xd800 && unit <= 0xdfff) this.writable = false;
      out += String.fromCharCode(unit);
    }
  }

  private hex(): number {
    const digits = this.text.slice(this.at, this.at + 4);
    if (!/^[0-9a-fA-F]{4}$/.test(digits)) throw new Unreadable();
    this.at += 4;
    return parseInt(digits, 16);
  }

  private number(): unknown {
    NUMBER.lastIndex = this.at;
    const match = NUMBER.exec(this.text);
    if (match === null) throw new Unreadable();
    const text = match[0];
    this.at += text.length;
    if (match[2] === undefined && match[3] === undefined) {
      if (text.replace("-", "").length > DIGITS) {
        this.writable = false;
        return UNWRITABLE;
      }
      const number = Number(text);
      return Number.isSafeInteger(number) ? number : SOURCE.rawJSON(text);
    }
    const number = Number(text);
    if (!Number.isFinite(number)) {
      this.writable = false;
      return UNWRITABLE;
    }
    return number;
  }
}
