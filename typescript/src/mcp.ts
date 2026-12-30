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
import {
  ASCII,
  DEPTH,
  DIGITS,
  ESCAPES,
  NUMBER,
  SOURCE,
  UNWRITABLE,
  Unreadable,
  aborted,
  bracketable,
  canonical,
  compact,
  decode,
  hextets,
  ipv4,
  isObject,
  method,
  normalized,
  partition,
  read,
  split,
  whole,
  type JsonObject,
} from "./wire.js";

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
