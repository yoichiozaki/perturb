/**
 * Faults on the traffic of an Agent2Agent (A2A) client that delegates tasks to
 * remote agents over JSON-RPC.
 *
 * An agent that calls another agent sends it a message, and the remote agent
 * answers with a message or with a task that it runs to an end state.
 * wireFetch() wraps the fetch of an A2A client, such as the A2A JavaScript
 * SDK's, and turns every message that the client sends to a remote agent the
 * host names into an invocation of that agent's operation, so the client's own
 * error handling meets the faults. This is the port of the Python
 * perturb.adapters.a2a and the .NET A2AWireHandler; conformance/a2a-wire.json
 * pins them for all three. It needs no A2A package: it reads the JSON-RPC
 * binding of A2A protocol 1.0.
 */
import { randomUUID } from "node:crypto";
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

// The adapters do not depend on each other, so these repeat those of the fetch
// and MCP adapters.

/** The fetch function a client calls: the global one, or any with its signature. */
export type Fetch = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

/** What a write's commit probe observes, before and after the call. */
export type Probe = () => unknown;

/** A read's fixture: the answer for a replace fault's label and the message sent. */
export type Fixture = (label: string, message: Record<string, unknown>) => unknown;

// The methods that send a remote agent a message, in protocol 1.0 and 0.3.
const SENDS: ReadonlySet<string> = new Set(["SendMessage", "SendStreamingMessage"]);
const LEGACY: ReadonlySet<string> = new Set(["message/send", "message/stream"]);
const TASK_FAILED = "task_failed";
const AFTER_COMMIT = "task_failed_after_commit";

// The methods that ask a remote agent about a task, in protocol 1.0.
const TASK_METHODS: ReadonlySet<string> = new Set(["GetTask", "CancelTask", "SubscribeToTask"]);

// The message in flight. The task_failed handlers check it;
// task_failed_after_commit marks it with the injection's attempt and rule, and
// the adapter answers it after the remote agent has.
class Flight {
  after: readonly [number, number] | null = null;
  sent = false;

  constructor(readonly operation: string) {}
}

function flight(context: FaultContext, kind: string): Flight {
  const call = carried();
  if (!(call instanceof Flight) || call.operation !== context.fault.operation) {
    throw new Error(
      `Fault kind '${kind}' acts on a message to a remote A2A agent, so ` +
        `'${context.fault.operation}' must be the operation of an agent that a wireFetch observes`,
    );
  }
  return call;
}

async function failTask(context: FaultContext): Promise<"continue" | "fail"> {
  flight(context, TASK_FAILED);
  return "fail";
}

async function failAfterCommit(context: FaultContext): Promise<"continue" | "fail"> {
  flight(context, AFTER_COMMIT).after = [context.attempt, context.rule];
  return "continue";
}

/** Pass to run(..., { interventions }), with any others, to enable task_failed and task_failed_after_commit. */
export const INTERVENTIONS: Readonly<Record<string, Intervention>> = Object.freeze({
  [TASK_FAILED]: failTask,
  [AFTER_COMMIT]: phased("response", failAfterCommit),
});

const OFFERS: ReadonlySet<string> = new Set(Object.keys(INTERVENTIONS));

// A request reaches an agent at its endpoint. The three SDKs compute the
// endpoint by the same steps, so that they agree on which URLs are one endpoint
// whatever their URL libraries keep or rewrite.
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
 * that httpx sends, which has already written a name in its ASCII form. A
 * fetch gets a request's URL as the caller wrote it, so a name outside ASCII is
 * converted here when convert is true; an agent's must be written in ASCII.
 */
function endpoint(url: string, convert: boolean): string | null {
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
    if (!ASCII.test(host)) {
      if (!convert) return null;
      host = domainToASCII(host);
    }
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

export interface WireFetchOptions {
  /** The URL of each remote agent's JSON-RPC endpoint, as its agent card states it, and the operation that a message to it invokes. */
  readonly agents: Readonly<Record<string, string>>;
  /** A commit probe for every write that an agent's operation is. */
  readonly commits?: Readonly<Record<string, Probe>>;
  /** A fixture for reads whose replace answer should look like the agent's. */
  readonly fixtures?: Readonly<Record<string, Fixture>>;
  /** The agent each call belongs to; "agent" by default. */
  readonly agent?: string;
}

/**
 * Wrap inner, the fetch of an A2A client, for one arm: every message that it
 * sends to one of agents becomes an invocation of that agent's operation. Give
 * the result to the client as its fetch.
 *
 * agents maps the URL of each remote agent's JSON-RPC endpoint, as its agent
 * card states it, to the operation that a message to it invokes. A request
 * reaches an agent when its scheme, port, host and path name the same
 * endpoint, computed by the same steps in the three SDKs: a numeric host is
 * the IPv4 address that .NET's Uri reads, an IPv6 address is canonical, a name
 * is compared in lower case, and the path is normalized as RFC 3986 section
 * 6.2.2 says, without a trailing slash. An agent's host must be written in
 * ASCII, an internationalized name in Punycode, and an IPv6 address without a
 * zone, and its URL may hold no space or control character; a request's host
 * outside ASCII is compared in its ASCII form, as Python's client sends it,
 * and a request whose host has a zone reaches no agent. Each operation must be
 * registered, a write needs a commit probe, and fixtures answer only reads. A
 * message is a SendMessage or SendStreamingMessage request of protocol 1.0. A
 * message of protocol 0.3, a JSON-RPC batch with a message, or a message
 * request that the SDKs could not write back in an answer (a lone surrogate,
 * an integer of more than 4300 digits or a number beyond a double) to one of
 * the agents ends the arm as Infrastructure Error. A request is read as the
 * MCP adapter reads one, and one nested more than 64 arrays and objects deep is
 * not read. Every other request, response and stream passes unobserved,
 * including the agent card and the task methods, except for a task that a
 * fault failed (below). A message's response, including the whole event
 * stream of a streaming message, is read before it is returned, so a write's
 * commit probe runs after the remote agent has answered.
 *
 * fail, and any custom kind that fails, does not send the message and answers
 * 500. timeout does not send it and rejects with the DOMException named
 * TimeoutError. response_loss sends it and, after the write commits, rejects
 * with the TypeError of a connection that closed before the response. delay
 * waits and then sends it. replace does not send it and answers with a message
 * from the agent: a fixture's answer that is an object is the JSON-RPC result
 * itself, { message } or { task }; any other answer, or the fault's label
 * without a fixture, is the single text part of the agent's message, a string
 * as it is and other values as compact JSON. task_failed, enabled by
 * INTERVENTIONS, does not send the message and answers that the agent failed
 * the task: a task in TASK_STATE_FAILED whose status message says "Perturb
 * injected task_failed" and whose history holds the message.
 * task_failed_after_commit acts in the response phase: it sends the message,
 * so the remote agent runs it and a write commits, and then answers in the
 * same shape that the agent failed the task, with the task and context ids of
 * the agent's own answer. It is applied only when the agent answered with a
 * JSON-RPC result, every event of a stream being one, nested at most 64 arrays
 * and objects deep; an id in it that is not a non-empty string of Unicode
 * text is skipped. It is ineffective, and the agent's answer reaches the
 * client unchanged, when the message was not sent, the agent answered anything
 * else, or a later rule or the exchange ended the call. A streaming message
 * gets either failed task as a stream of one event.
 *
 * The adapter keeps each task that it answered as failed, so that the agent's
 * answers about it agree with the fault. A GetTask, CancelTask or
 * SubscribeToTask request of protocol 1.0 for that task id, to the same agent,
 * is not sent and is answered as the A2A Python SDK's server answers about a
 * failed task: GetTask with the task, without its history when the request's
 * historyLength is 0; CancelTask with the JSON-RPC error -32002, "Task cannot
 * be canceled"; and SubscribeToTask with the JSON-RPC error -32004, "Task <id>
 * is in terminal state: TASK_STATE_FAILED". These answers are not invocations
 * and record nothing. A GetTask whose historyLength is not an integer from 0
 * to 2**31 - 1, and a request read as a message request would not be, passes
 * to the agent.
 */
export function wireFetch(session: Session, inner: Fetch, options: WireFetchOptions): Fetch {
  if (!(session instanceof Session)) throw new TypeError("wireFetch needs the arm's Session");
  const agents = Object.entries(options?.agents ?? {});
  const commits = new Map(Object.entries(options?.commits ?? {}));
  const fixtures = new Map(Object.entries(options?.fixtures ?? {}));
  if (agents.length === 0) throw new ValidationError("Name at least one A2A agent and its operation");
  const endpoints = new Map<string, string>();
  for (const [url, operation] of agents) {
    // .NET's Uri trims or escapes a space or control character that urlsplit
    // keeps or strips, so an agent's URL may hold none.
    const plain = !/[\u0000-\u0020\u007f]/.test(url);
    const at = plain ? endpoint(url, false) : null;
    if (at === null) {
      throw new ValidationError(
        "An A2A agent needs an absolute http or https URL without spaces or control characters, " +
          `whose host is written in ASCII without an IPv6 zone, not '${url}'`,
      );
    }
    if (endpoints.has(at)) throw new ValidationError(`A2A agent '${url}' is named twice`);
    if (!session.operations.has(operation)) {
      throw new ValidationError(`A2A agent '${url}' invokes '${operation}', which is not registered`);
    }
    endpoints.set(at, operation);
  }
  const missing = [...new Set(endpoints.values())]
    .filter((name) => session.operations.get(name) === "write" && !commits.has(name))
    .sort();
  if (missing.length > 0) throw new ValidationError(`Provide a commit probe for ${missing.join(", ")}`);
  for (const name of [...fixtures.keys()].sort()) {
    const kind = session.operations.get(name);
    if (kind !== "read") {
      const state = kind === undefined ? "is not registered" : `is a ${kind}`;
      throw new ValidationError(`A fixture needs a read operation; '${name}' ${state}`);
    }
  }
  if (typeof inner !== "function") throw new TypeError("Pass the fetch that reaches the A2A agents");
  const wire = new Wire(session, inner, endpoints, commits, fixtures, label(options?.agent ?? "agent"));
  return (input, init) => wire.send(input, init);
}

type Task = Record<string, unknown> & { readonly id: string };

class Wire {
  private readonly port: Port;
  // The tasks answered as failed, by agent and task id.
  private readonly failed = new Map<string, Task>();

  constructor(
    session: Session,
    private readonly inner: Fetch,
    private readonly endpoints: ReadonlyMap<string, string>,
    private readonly commits: ReadonlyMap<string, Probe>,
    private readonly fixtures: ReadonlyMap<string, Fixture>,
    private readonly agent: string,
  ) {
    this.port = new Port(session);
  }

  async send(input: string | URL | Request, init: RequestInit | undefined): Promise<Response> {
    const request = input instanceof Request ? input : null;
    const at = endpoint(request !== null ? request.url : String(input), true);
    const name = at === null ? undefined : this.endpoints.get(at);
    if (at === null || name === undefined) return this.inner(input, init);
    const verb = (init?.method ?? request?.method ?? "GET").toUpperCase();
    let body: Uint8Array | null = null;
    if (verb === "POST") [body, init] = await read(input, init);
    const parsed = body === null ? null : readJson(body);
    const asked = taskRequest(parsed);
    if (asked !== null) {
      const [rpcId, method, task, history] = asked;
      const failed = this.failed.get(JSON.stringify([at, task]));
      if (failed === undefined) return this.inner(input, init);
      return about(rpcId, method, failed, history);
    }
    const message = messageOf(parsed);
    if (message === null) return this.inner(input, init);
    if (message === "batch") {
      throw this.port.defect(new Error("A JSON-RPC batch that sends an A2A message is not supported"));
    }
    if (message === "legacy") {
      throw this.port.defect(
        new Error("A2A protocol 0.3 is not supported; send messages with protocol 1.0's SendMessage or SendStreamingMessage"),
      );
    }
    if (message === "unwritable") {
      throw this.port.defect(
        new Error(
          "An A2A message request must hold only Unicode text, integers of at most 4300 digits " +
            "and finite numbers, which the SDKs can write back; this one does not",
        ),
      );
    }
    const [rpcId, method, sent] = message;
    const call = new Flight(name);
    let response: Response;
    try {
      response = await carrying(call, () => this.dispatch(input, init, rpcId, method, name, sent, call));
    } catch (error) {
      // A later rule or the exchange ended the call before the failed task. A
      // stop or the caller's abort leaves it unknown.
      if (call.after !== null && !(error instanceof ExperimentStopped) && !aborted(input, init)) {
        this.port.expose(call.after[0], call.after[1], false);
      }
      if (!(error instanceof Injected)) throw error;
      if (error.kind === "timeout") throw new DOMException("Perturb injected a read timeout", "TimeoutError");
      if (error.kind === "response_loss") {
        throw new TypeError("Perturb injected response_loss: the connection closed before the response");
      }
      if (error.kind === TASK_FAILED) {
        const result = failedTask(sent, TASK_FAILED);
        const reply = replied(rpcId, method, result);
        this.failed.set(JSON.stringify([at, result.task.id]), result.task);
        return reply;
      }
      return new Response(`Perturb injected ${error.kind}`, { status: 500 });
    }
    if (call.after === null) return response;
    const ids = call.sent ? await remote(response) : null;
    if (ids === null) {
      this.port.expose(call.after[0], call.after[1], false);
      return response;
    }
    const result = failedTask(sent, AFTER_COMMIT, ...ids);
    const reply = replied(rpcId, method, result);
    this.failed.set(JSON.stringify([at, result.task.id]), result.task);
    this.port.expose(call.after[0], call.after[1], true);
    return reply;
  }

  private dispatch(
    input: string | URL | Request,
    init: RequestInit | undefined,
    rpcId: unknown,
    method: string,
    name: string,
    message: Record<string, unknown>,
    call: Flight,
  ): Promise<Response> {
    const send = async (): Promise<Response> => {
      const response = await whole(await this.inner(input, init));
      call.sent = true;
      return response;
    };
    // The request's own signal: an aborted request is neither sent nor answered by an injection (#48).
    const options = {
      agent: this.agent,
      offers: OFFERS,
      signal: init?.signal ?? (input instanceof Request ? input.signal : null),
    };
    const capability = this.port.operations.get(name) as Capability;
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
        replied(rpcId, method, answered(message, fixture === undefined ? fault : fixture(fault, { ...message })));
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

type Message = readonly [unknown, string, Record<string, unknown>];

/**
 * The id, method and A2A message of a request that sends one, or what else it
 * is: "unwritable" marks one that the SDKs could not write back in an answer.
 */
function messageOf(read: Read | null): Message | "batch" | "legacy" | "unwritable" | null {
  if (read === null) return null;
  const body = read.value;
  if (Array.isArray(body)) {
    return body.some((m) => {
      const name = method(m);
      return name !== null && (SENDS.has(name) || LEGACY.has(name));
    })
      ? "batch"
      : null;
  }
  if (!isObject(body)) return null;
  const name = method(body);
  if (name !== null && LEGACY.has(name)) return "legacy";
  if (name === null || !SENDS.has(name) || !Object.hasOwn(body, "id")) return null;
  if (!read.writable) return "unwritable";
  const params = body["params"];
  const message = isObject(params) ? params["message"] : undefined;
  return [body["id"], name, isObject(message) ? { ...message } : {}];
}

function method(message: unknown): string | null {
  const value = isObject(message) ? message["method"] : undefined;
  return typeof value === "string" ? value : null;
}

type Asked = readonly [unknown, string, string, number | null];

/**
 * The id, method, task id and history length of a request about a task, or
 * null. Its JSON-RPC id must be one that the SDKs can write back, its task id a
 * non-empty string of Unicode text, and a GetTask's historyLength, when
 * stated, an integer from 0 to 2**31 - 1.
 */
function taskRequest(read: Read | null): Asked | null {
  const body = read?.value;
  const name = method(body);
  if (read === null || !isObject(body) || name === null || !TASK_METHODS.has(name) || !Object.hasOwn(body, "id")) {
    return null;
  }
  const params = body["params"];
  const task = isObject(params) ? id(params["id"]) : null;
  if (!read.writable || task === null) return null;
  const history = name === "GetTask" ? (params as JsonObject)["historyLength"] : null;
  if (history === undefined || history === null) return [body["id"], name, task, null];
  // Python reads 1.0 as a float, which is no integer.
  const real = read.reals.get(params as JsonObject)?.has("historyLength") === true;
  if (typeof history !== "number" || real || !Number.isInteger(history) || history < 0 || history >= 2 ** 31) {
    return null;
  }
  return [body["id"], name, task, history];
}

/**
 * What the A2A Python SDK's server answers about a failed task. GetTask gets
 * the task, without its history, which holds one message, when historyLength
 * is 0; the others get the SDK's errors without their ErrorInfo data.
 */
function about(rpcId: unknown, method: string, task: Task, history: number | null): Response {
  let reply: Record<string, unknown>;
  if (method === "GetTask") {
    const result = Object.fromEntries(Object.entries(task).filter(([key]) => key !== "history" || history !== 0));
    reply = { result };
  } else if (method === "CancelTask") {
    reply = { error: { code: -32002, message: "Task cannot be canceled" } };
  } else {
    reply = { error: { code: -32004, message: `Task ${task.id} is in terminal state: TASK_STATE_FAILED` } };
  }
  return json({ jsonrpc: "2.0", id: rpcId, ...reply });
}

/** The result of a replaced message: an object as it is, anything else as the text of the agent's message. */
function answered(message: Record<string, unknown>, answer: unknown): Record<string, unknown> {
  if (isRecord(answer)) return { ...answer };
  const text = typeof answer === "string" ? answer : compact(answer);
  const reply: Record<string, unknown> = { messageId: made(), role: "ROLE_AGENT", parts: [{ text }] };
  const context = message["contextId"];
  if (typeof context === "string") reply["contextId"] = context;
  return { message: reply };
}

/**
 * The result of a task that the agent failed: the agent's own task, else the
 * message's, else a new one, with the message in its history.
 */
function failedTask(
  message: Record<string, unknown>,
  kind: string,
  task: string | null = null,
  context: string | null = null,
): { task: Task } {
  const taskId = task || id(message["taskId"]) || made();
  const contextId = context || id(message["contextId"]) || made();
  const status = {
    messageId: made(),
    contextId,
    taskId,
    role: "ROLE_AGENT",
    parts: [{ text: `Perturb injected ${kind}` }],
  };
  return {
    task: {
      id: taskId,
      contextId,
      status: { state: "TASK_STATE_FAILED", message: status },
      history: [{ ...message, contextId, taskId }],
    },
  };
}

/** A made-up id, as Python's uuid4().hex writes one. */
function made(): string {
  return randomUUID().replaceAll("-", "");
}

/**
 * The data of each server-sent event in text. Lines end with CR, LF or CRLF, a
 * blank line ends an event, an event's data lines join with LF, and an event
 * that the body leaves unterminated is dropped, as a client drops it.
 */
function events(text: string): string[] {
  const found: string[] = [];
  let data: string[] = [];
  for (const line of text.replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n").slice(0, -1)) {
    if (!line) {
      if (data.length > 0) found.push(data.join("\n"));
      data = [];
      continue;
    }
    const [field, colon, value] = partition(line, ":");
    if (field === "data") data.push(colon && value.startsWith(" ") ? value.slice(1) : value);
  }
  return found;
}

// A surrogate that is not half of a pair.
const LONE = /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/;

/** A task or context id: a non-empty string of Unicode text. */
function id(value: unknown): string | null {
  return typeof value === "string" && value !== "" && !LONE.test(value) ? value : null;
}

const PARTS: ReadonlyArray<readonly [string, string]> = [
  ["task", "id"],
  ["message", "taskId"],
  ["statusUpdate", "taskId"],
  ["artifactUpdate", "taskId"],
];

/**
 * The task and context ids of the agent's answer to a message, or null when
 * the answer is not a JSON-RPC result: a 200 response whose JSON body has a
 * result, or whose event stream has at least one event and a result in every
 * event, nested at most DEPTH deep. An id that is not a non-empty string of
 * Unicode text is skipped.
 */
async function remote(response: Response): Promise<[string | null, string | null] | null> {
  if (response.status !== 200) return null;
  // Python decodes as utf-8-sig, replacing what is not UTF-8, as TextDecoder does.
  const text = new TextDecoder().decode(await response.clone().arrayBuffer());
  const media = partition(response.headers.get("content-type") ?? "", ";")[0].trim().toLowerCase();
  const bodies = media === "text/event-stream" ? events(text) : [text];
  const results: unknown[] = [];
  for (const body of bodies) {
    const reply = readText(body)?.value;
    if (!isObject(reply) || !Object.hasOwn(reply, "result") || Object.hasOwn(reply, "error")) return null;
    results.push(reply["result"]);
  }
  if (results.length === 0) return null;
  let task: string | null = null;
  let context: string | null = null;
  for (const result of results) {
    if (!isObject(result)) continue;
    for (const [key, field] of PARTS) {
      const part = result[key];
      if (!isObject(part)) continue;
      task = task || id(part[field]);
      context = context || id(part["contextId"]);
    }
  }
  return [task, context];
}

/** A JSON-RPC response with result: a stream of one event for a streaming message. */
function replied(rpcId: unknown, method: string, result: unknown): Response {
  const envelope = { jsonrpc: "2.0", id: rpcId, result };
  if (method === "SendStreamingMessage") {
    return new Response(`data: ${written(envelope)}\n\n`, {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }
  return json(envelope);
}

function json(value: unknown): Response {
  return new Response(written(value), { status: 200, headers: { "content-type": "application/json" } });
}

/** value as JSON, an integer that a fixture returns as a bigint written exactly. */
function written(value: unknown): string {
  return JSON.stringify(value, (_, item: unknown) => (typeof item === "bigint" ? SOURCE.rawJSON(item.toString()) : item));
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value) && !SOURCE.isRawJSON(value);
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

// A request or answer nested deeper than this is not read, in any SDK. A failed
// task's history holds the message two levels deeper than the request does, so
// the SDKs parse and write every echo with their defaults.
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

interface Read {
  readonly value: unknown;
  /** Whether every value, the ones a repeated property hides included, can be written back. */
  readonly writable: boolean;
  /** The properties of each object whose value is written with a fraction or an exponent, which Python reads as a float. */
  readonly reals: WeakMap<JsonObject, Set<string>>;
}

/**
 * A request's JSON as Python's json.loads reads the bytes decoded with
 * surrogateescape; null for text that is not JSON or nests deeper than DEPTH.
 */
function readJson(bytes: Uint8Array): Read | null {
  return readText(decode(bytes));
}

/** text as Python's json.loads reads it, or null, as readJson says. */
function readText(text: string): Read | null {
  const reader = new Reader(text);
  try {
    const value = reader.value(1);
    reader.space();
    if (reader.at < reader.text.length) return null;
    return { value, writable: reader.writable, reals: reader.reals };
  } catch (error) {
    if (error instanceof Unreadable) return null;
    throw error;
  }
}

class Reader {
  at = 0;
  writable = true;
  readonly reals = new WeakMap<JsonObject, Set<string>>();
  // Whether the number last read has a fraction or an exponent.
  private real = false;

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
      const item = this.value(level + 1);
      found[key] = item;
      const reals = this.reals.get(found);
      if (typeof item === "number" && this.real) {
        if (reals === undefined) this.reals.set(found, new Set([key]));
        else reals.add(key);
      } else reals?.delete(key);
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
    this.real = match[2] !== undefined || match[3] !== undefined;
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
