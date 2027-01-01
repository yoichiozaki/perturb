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
  detached,
  disconnected,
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
const CANCELED = "task_canceled";
const INPUT = "task_input_required";
// The state of the agent's own task that each kind acting after the agent
// answered gives it.
const STATES: Readonly<Record<string, string>> = Object.freeze({
  [AFTER_COMMIT]: "TASK_STATE_FAILED",
  [CANCELED]: "TASK_STATE_CANCELED",
  [INPUT]: "TASK_STATE_INPUT_REQUIRED",
});

// The methods that ask a remote agent about a task, in protocol 1.0.
const TASK_METHODS: ReadonlySet<string> = new Set(["GetTask", "CancelTask", "SubscribeToTask"]);

// The message in flight. The task_failed handlers check it; the kinds that act
// after the agent answered mark it with the injection's attempt and rule and
// the state they give the task, and the adapter answers it after the remote
// agent has.
class Flight {
  after: readonly [number, number] | null = null;
  state = "";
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

function after(kind: string): Intervention {
  return phased("response", async (context: FaultContext): Promise<"continue" | "fail"> => {
    const call = flight(context, kind);
    call.after = [context.attempt, context.rule];
    call.state = kind;
    return "continue";
  });
}

/**
 * Pass to run(..., { interventions }), with any others, to enable task_failed,
 * task_failed_after_commit, task_canceled and task_input_required.
 */
export const INTERVENTIONS: Readonly<Record<string, Intervention>> = Object.freeze({
  [TASK_FAILED]: failTask,
  [AFTER_COMMIT]: after(AFTER_COMMIT),
  [CANCELED]: after(CANCELED),
  [INPUT]: after(INPUT),
});

const OFFERS: ReadonlySet<string> = new Set(Object.keys(INTERVENTIONS));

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
 * gets either failed task as a stream of one event. task_canceled and
 * task_input_required, enabled by INTERVENTIONS too, act as
 * task_failed_after_commit does but answer the agent's own task in
 * TASK_STATE_CANCELED or TASK_STATE_INPUT_REQUIRED, whose status message says
 * "Perturb injected <kind>".
 *
 * The adapter keeps each task that a fault answered, so that the agent's
 * answers about it agree with the fault. A GetTask, CancelTask or
 * SubscribeToTask request of protocol 1.0 for that task id, to the same agent,
 * is not sent and is answered as the A2A Python SDK's server answers about a
 * task in that state: GetTask with the task, without its history when the
 * request's historyLength is 0. For a failed or canceled task, which is
 * terminal, CancelTask gets the JSON-RPC error -32002, "Task cannot be
 * canceled", and SubscribeToTask the JSON-RPC error -32004, "Task <id> is in
 * terminal state: <state>". For a task that requires input, CancelTask gets
 * the task in TASK_STATE_CANCELED, as the SDK's server answers when the agent
 * cancels it without a message: the status message moves to the end of the
 * history and the status has none. The task stays canceled from then on.
 * SubscribeToTask gets a stream of one event, the task, which ends there,
 * where the SDK's server keeps it open for updates that a fault never makes.
 * These answers are not invocations and record nothing. A GetTask whose
 * historyLength is not an integer from 0 to 2**31 - 1, and a request read as a
 * message request would not be, passes to the agent.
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
  // The tasks that a fault answered, by agent and task id.
  private readonly tasks = new Map<string, Task>();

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
      const [rpcId, method, taskId, history] = asked;
      const key = JSON.stringify([at, taskId]);
      const task = this.tasks.get(key);
      if (task === undefined) return this.inner(input, init);
      const status = task["status"] as Record<string, unknown>;
      if (method === "CancelTask" && status["state"] === WAITING) {
        // As the SDK's server cancels a waiting task whose executor cancels it
        // without a message.
        const ended: Task = {
          ...task,
          status: { state: ENDED },
          history: [...(task["history"] as unknown[]), status["message"]],
        };
        this.tasks.set(key, ended);
        return replied(rpcId, method, ended);
      }
      return about(rpcId, method, task, history);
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
    const url = request !== null ? request.url : String(input);
    const headers = detached(new Headers(init?.headers ?? request?.headers));
    const copied = body;
    // A message that a late injection held, sent after its call ended (ADR
    // 0064): a copy, without the client's signal, read whole.
    const complete = async (): Promise<Response> =>
      whole(await this.inner(url, { method: verb, headers, body: copied }));
    let response: Response;
    try {
      response = await carrying(call, () => this.dispatch(input, init, rpcId, method, name, sent, call, complete));
    } catch (error) {
      // A later rule or the exchange ended the call before the task in its new
      // state. A stop or the caller's abort leaves it unknown.
      if (call.after !== null && !(error instanceof ExperimentStopped) && !aborted(input, init)) {
        this.port.expose(call.after[0], call.after[1], false);
      }
      if (!(error instanceof Injected)) throw error;
      if (error.kind === "timeout") throw new DOMException("Perturb injected a read timeout", "TimeoutError");
      if (error.kind === "response_loss") {
        throw disconnected("Perturb injected response_loss: the connection closed before the response");
      }
      if (error.kind === TASK_FAILED) {
        const result = taskOf(sent, TASK_FAILED, "TASK_STATE_FAILED");
        const reply = replied(rpcId, method, result);
        this.tasks.set(JSON.stringify([at, result.task.id]), result.task);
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
    const result = taskOf(sent, call.state, STATES[call.state]!, ...ids);
    const reply = replied(rpcId, method, result);
    this.tasks.set(JSON.stringify([at, result.task.id]), result.task);
    this.port.expose(call.after[0], call.after[1], true);
    return reply;
  }

  private async dispatch(
    input: string | URL | Request,
    init: RequestInit | undefined,
    rpcId: unknown,
    method: string,
    name: string,
    message: Record<string, unknown>,
    call: Flight,
    complete: () => Promise<Response>,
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
      // Set once the call ended. A late injection's message is sent after
      // that, when the client stopped waiting and may have aborted its signal,
      // so it goes as a copy.
      let ended = false;
      try {
        return await this.port.write(
          name,
          async () => {
            const held = ended;
            const before = await this.observe(probe);
            let response: Response;
            try {
              response = await (held ? complete() : send());
            } catch (error) {
              if (error instanceof ExperimentStopped || !(error instanceof Error) || (!held && aborted(input, init))) {
                throw error;
              }
              return Receipt.failed<Response>(error, await this.settled(probe, before));
            }
            return new Receipt(response, !isDeepStrictEqual(await this.observe(probe), before));
          },
          options,
        );
      } finally {
        ended = true;
      }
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
 * What the A2A Python SDK's server answers about a task that a fault answered,
 * other than the cancellation of one that requires input. GetTask gets the
 * task, without its history, which holds one message, when historyLength is 0.
 * A subscription to a task that requires input gets the task as a stream of
 * one event; about a terminal task, the others get the SDK's errors without
 * their ErrorInfo data.
 */
function about(rpcId: unknown, method: string, task: Task, history: number | null): Response {
  const state = (task["status"] as Record<string, unknown>)["state"];
  let reply: Record<string, unknown>;
  if (method === "GetTask") {
    const result = Object.fromEntries(Object.entries(task).filter(([key]) => key !== "history" || history !== 0));
    reply = { result };
  } else if (method === "SubscribeToTask" && state === WAITING) {
    return replied(rpcId, method, { task });
  } else if (method === "CancelTask") {
    reply = { error: { code: -32002, message: "Task cannot be canceled" } };
  } else {
    reply = { error: { code: -32004, message: `Task ${task.id} is in terminal state: ${String(state)}` } };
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

// The state of a task that waits for input, and the state that canceling it gives.
const WAITING = "TASK_STATE_INPUT_REQUIRED";
const ENDED = "TASK_STATE_CANCELED";

/**
 * The result of a task that the agent left in state: the agent's own task,
 * else the message's, else a new one, with the message in its history.
 */
function taskOf(
  message: Record<string, unknown>,
  kind: string,
  state: string,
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
      status: { state, message: status },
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

/** A JSON-RPC response with result: a stream of one event for a streaming message or a subscription. */
function replied(rpcId: unknown, method: string, result: unknown): Response {
  const envelope = { jsonrpc: "2.0", id: rpcId, result };
  if (method === "SendStreamingMessage" || method === "SubscribeToTask") {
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
