/**
 * Model-call faults at the HTTP layer for any client that takes a fetch
 * function, such as the OpenAI and Azure OpenAI SDKs.
 *
 * Faults surface as real HTTP responses or fetch errors, so the client SDK's
 * own error types and retry policy run. Every attempt, including SDK retries,
 * is one invocation of the operation. This is the port of the Python
 * FaultTransport and the .NET FaultHttpHandler; conformance/truncate.json,
 * content-filter.json, malformed-arguments.json and prompt-filter.json pin
 * what each kind makes of a response for all three.
 */
import {
  ExperimentStopped,
  Injected,
  Port,
  Session,
  carried,
  carrying,
  phased,
  type FaultContext,
  type Intervention,
} from "./engine.js";
import { ValidationError, label } from "./model.js";

/** The fetch function a client calls: the global one, or any with its signature. */
export type Fetch = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

/** The status each failing kind answers with. */
export const STATUS: Readonly<Record<string, number>> = Object.freeze({
  fail: 500,
  server_error: 500,
  rate_limit: 429,
  overloaded: 503,
});

type Api = "chat" | "responses";

// The request in flight: its operation, the model API it calls, if any, and
// the fault that rewrites its response (cut or a rewriting kind). A fault
// handler marks that fault on this object, with the attempt and rule of every
// effect it continued, so that the adapter can report which one changed the
// response. Only the last of them acts.
class Flight {
  effect: string | null = null;
  readonly injections: Array<readonly [number, number]> = [];

  constructor(
    readonly operation: string,
    readonly api: Api | null,
  ) {}
}

// Kinds that rewrite the real response of a model API, and all kinds that act
// only on a model API request.
const REWRITES: ReadonlySet<string> = new Set(["content_filter", "malformed_arguments", "truncate"]);
const MODEL_KINDS: ReadonlySet<string> = new Set([...REWRITES, "prompt_filter"]);

async function signal(context: FaultContext): Promise<"continue" | "fail"> {
  const flight = carried();
  const { kind, operation } = context.fault;
  if (!(flight instanceof Flight) || flight.operation !== operation) {
    throw new Error(
      `Fault kind '${kind}' acts on an HTTP response, so '${operation}' must be the operation of a faultFetch`,
    );
  }
  if (MODEL_KINDS.has(kind) && flight.api === null) {
    throw new Error(
      `Fault kind '${kind}' answers a Chat Completions or Responses request, and this request calls neither`,
    );
  }
  if (kind === "cut" || REWRITES.has(kind)) {
    flight.effect = kind;
    flight.injections.push([context.attempt, context.rule]);
    return "continue";
  }
  return "fail";
}

// The kinds that continue act on the response; the others fail before sending.
const RESPONSE = phased("response", signal);

/** Pass to run(..., { interventions }) to enable the custom HTTP fault kinds. */
export const INTERVENTIONS: Readonly<Record<string, Intervention>> = Object.freeze({
  rate_limit: signal,
  server_error: signal,
  overloaded: signal,
  cut: RESPONSE,
  content_filter: RESPONSE,
  malformed_arguments: RESPONSE,
  prompt_filter: signal,
  truncate: RESPONSE,
});

// Exploration tries these kinds at every request: the rewrites only where the
// request calls a model API. The status kinds are left to the fail signal,
// which returns 500 at the same place.
const OFFERS: ReadonlySet<string> = new Set(["cut"]);
const MODEL_OFFERS: ReadonlySet<string> = new Set(["cut", ...MODEL_KINDS]);

// What Azure OpenAI answers a filtered prompt; conformance/prompt-filter.json pins it.
const PROMPT_FILTERED = {
  error: {
    message:
      "Perturb injected prompt_filter: the response was filtered due to the prompt " +
      "triggering Azure OpenAI's content management policy.",
    type: null,
    param: "prompt",
    code: "content_filter",
    status: 400,
    innererror: { code: "ResponsibleAIPolicyViolation" },
  },
};

// A rewritten body is decoded and has a new length.
const DROPPED: ReadonlySet<string> = new Set(["content-length", "content-encoding", "transfer-encoding"]);

// Statuses whose response has no body.
const BODILESS: ReadonlySet<number> = new Set([101, 103, 204, 205, 304]);

export interface FaultFetchOptions {
  /** The call operation each request is; "model" by default. */
  readonly operation?: string;
  /** The agent each request belongs to; "agent" by default. */
  readonly agent?: string;
  /** A note to record when the provider itself fails; none by default. */
  readonly errorNote?: string;
}

/**
 * Wrap inner, the fetch that reaches the model, for one arm: each request is a
 * call of options.operation, registered as call. Give the result to the
 * client, as new OpenAI({ fetch }).
 *
 * timeout rejects with the DOMException named TimeoutError that fetch rejects
 * with when its signal times out. fail and server_error answer 500, rate_limit
 * 429 and overloaded 503, each with retry-after: 0. delay waits and then sends
 * the real request. cut sends the real request and returns the real status and
 * headers, but the body stops after the first half of its bytes with the
 * TypeError fetch raises when the connection closes, as when a proxy drops it:
 * a stream yields its first events and then fails, and a client that reads the
 * whole body fails as on a lost connection. fetch has already decoded the body,
 * so the half is of its decoded bytes; a status without a body rejects at once.
 * truncate returns the real response to a Chat Completions or Responses request
 * as if it had hit the output limit: the first half of its text, by code
 * points, no tool calls, and the length stop (finish_reason length; status
 * incomplete for max_output_tokens), streamed or not. malformed_arguments
 * returns the same real response with the arguments of every tool call cut to
 * their first half, so they no longer parse; text, stop reason and a response
 * without tool calls are unchanged. content_filter returns it as Azure OpenAI
 * returns a completion its content filter withheld: no text, no tool calls, and
 * the filter stop (finish_reason content_filter; status incomplete for
 * content_filter), streamed or not. For all three, a real error response passes
 * unchanged; on any other request, or a body that is not the API's result, the
 * arm ends as Infrastructure Error. A rewrite keeps the exact text of every
 * number it does not change. prompt_filter does not send the request and
 * answers a Chat Completions or Responses request as Azure OpenAI answers a
 * filtered prompt: 400, with error code content_filter and the inner error
 * ResponsibleAIPolicyViolation; on any other request the arm ends as
 * Infrastructure Error.
 *
 * With errorNote, a real response with status 400 or above, or a real error
 * other than an abort of the request's signal, records that note; injected
 * faults never do. An abort is not noted, nor reported as an outcome of the
 * effect, because the adapter cannot tell a client's timeout from its caller's
 * cancellation. Notes do not affect rules or checks, so a report can show the
 * provider's own failures without the observation changing a verdict.
 */
export function faultFetch(session: Session, inner: Fetch, options: FaultFetchOptions = {}): Fetch {
  const operation = options.operation ?? "model";
  if (session.operations.get(operation) !== "call") {
    throw new ValidationError(`Register '${operation}' as a call operation`);
  }
  if (typeof inner !== "function") throw new TypeError("Pass the fetch that reaches the model");
  const adapter = new FaultFetch(
    new Port(session),
    inner,
    operation,
    label(options.agent ?? "agent"),
    options.errorNote === undefined ? null : label(options.errorNote),
  );
  return (input, init) => adapter.send(input, init);
}

class FaultFetch {
  constructor(
    private readonly port: Port,
    private readonly inner: Fetch,
    private readonly operation: string,
    private readonly agent: string,
    private readonly errorNote: string | null,
  ) {}

  send(input: string | URL | Request, init: RequestInit | undefined): Promise<Response> {
    const flight = new Flight(this.operation, api(input));
    return carrying(flight, async () => {
      let response: Response;
      try {
        response = await this.port.call(this.operation, () => this.forward(input, init), {
          agent: this.agent,
          offers: flight.api === null ? OFFERS : MODEL_OFFERS,
        });
      } catch (error) {
        // A later rule or the real exchange ended the call first. An abort or a
        // stop leaves the effect unknown: nobody knows what it would have done.
        if (!(error instanceof ExperimentStopped) && !aborted(input, init)) this.expose(flight, false);
        if (error instanceof Injected) return injected(error.kind);
        throw error;
      }
      if (flight.effect === "cut") {
        const cut = await this.cut(response);
        this.expose(flight, true);
        return cut;
      }
      if (flight.effect !== null && REWRITES.has(flight.effect)) {
        const [rewritten, changed] = await this.rewrite(response, flight);
        this.expose(flight, changed);
        return rewritten;
      }
      return response;
    });
  }

  private async forward(input: string | URL | Request, init: RequestInit | undefined): Promise<Response> {
    let response: Response;
    try {
      response = await this.inner(input, init);
    } catch (error) {
      if (!aborted(input, init)) this.noteError();
      throw error;
    }
    if (response.status >= 400) this.noteError();
    return response;
  }

  private noteError(): void {
    if (this.errorNote !== null) this.port.note(this.errorNote, { agent: this.agent });
  }

  /** Report each continued effect: only the last one acts, and it is applied when it changed the response. */
  private expose(flight: Flight, changed: boolean): void {
    const last = flight.injections.length - 1;
    flight.injections.forEach(([attempt, rule], n) => this.port.expose(attempt, rule, changed && n === last));
    flight.injections.length = 0;
  }

  private async body(response: Response): Promise<Uint8Array> {
    try {
      return new Uint8Array(await response.arrayBuffer());
    } catch (error) {
      this.noteError();
      throw error;
    }
  }

  /** The real response, whose body stops halfway with a dropped connection. */
  private async cut(response: Response): Promise<Response> {
    const body = await this.body(response);
    const lost = (): TypeError =>
      new TypeError("Perturb cut the response body: the connection closed early");
    if (BODILESS.has(response.status)) throw lost();
    const kept = body.slice(0, Math.floor(body.length / 2));
    let sent = kept.length === 0;
    // Each read pulls once: first the kept half, then the error.
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (sent) {
          controller.error(lost());
        } else {
          sent = true;
          controller.enqueue(kept);
        }
      },
    });
    return new Response(stream, {
      status: response.status,
      statusText: response.statusText,
      headers: response.headers,
    });
  }

  /**
   * The real response, rewritten by the flight's fault, and whether the
   * rewrite changed what the client parses. A real error passes unchanged.
   */
  private async rewrite(response: Response, flight: Flight): Promise<[Response, boolean]> {
    if (response.status < 200 || response.status >= 300 || flight.api === null) return [response, false];
    const real = await this.body(response);
    const media = response.headers.get("content-type") ?? "";
    let body: Uint8Array;
    let changed: boolean;
    try {
      body = rewritten(flight.effect, flight.api, media, real);
      changed = !same(body, rewritten(null, flight.api, media, real));
    } catch (error) {
      throw this.port.defect(
        new Error(`Fault kind '${flight.effect}' cannot rewrite this response: ${(error as Error).message}`),
      );
    }
    const headers = new Headers();
    for (const [name, value] of response.headers) {
      if (!DROPPED.has(name.toLowerCase())) headers.append(name, value);
    }
    return [new Response(body, { status: response.status, statusText: response.statusText, headers }), changed];
  }
}

function injected(kind: string): Response {
  if (kind === "timeout") throw new DOMException("Perturb injected a read timeout", "TimeoutError");
  if (kind === "prompt_filter") {
    return new Response(JSON.stringify(PROMPT_FILTERED), {
      status: 400,
      headers: { "content-type": "application/json" },
    });
  }
  const status = STATUS[kind] ?? 500;
  return new Response(
    JSON.stringify({ error: { message: `Perturb injected ${kind}`, type: kind, code: String(status) } }),
    {
      status,
      headers: { "content-type": "application/json", "retry-after": "0", "retry-after-ms": "0" },
    },
  );
}

/** Whether the request's own signal aborted it. */
function aborted(input: string | URL | Request, init: RequestInit | undefined): boolean {
  const signal = init?.signal ?? (input instanceof Request ? input.signal : null);
  return signal?.aborted === true;
}

/** The model API a request calls, by its path, or null. */
function api(input: string | URL | Request): Api | null {
  let path: string;
  try {
    path = new URL(input instanceof Request ? input.url : input).pathname;
  } catch {
    return null;
  }
  if (path.endsWith("/chat/completions")) return "chat";
  if (path.endsWith("/responses")) return "responses";
  return null;
}

function same(a: Uint8Array, b: Uint8Array): boolean {
  return a.length === b.length && a.every((byte, i) => byte === b[i]);
}

// What the rewriting kinds make of a model response. truncate: the real one as
// if it had hit the output limit, with the first half of its text by code
// points, no tool calls, and the API's length stop. content_filter: the same
// with no text and the filter stop. malformed_arguments: the real one with the
// first half of each tool call's arguments.

/** A body that is not the result of the API a request called. */
class Unreadable extends Error {}

type Json = { [key: string]: unknown };

// JSON as it is written: a number a rewrite does not change keeps its exact
// text, as System.Text.Json's nodes keep it, so 1.0 stays 1.0 and an integer
// beyond 2^53 keeps its digits. Every other number is a JavaScript number.
const SOURCE = JSON as unknown as {
  parse(text: string, reviver: (key: string, value: unknown, context: { source?: string }) => unknown): unknown;
  rawJSON(text: string): object;
  isRawJSON(value: unknown): boolean;
};

function parse(text: string): unknown {
  return SOURCE.parse(text, (_key, value, context) =>
    typeof value === "number" &&
    context.source !== undefined &&
    !(Number.isSafeInteger(value) && /^-?[0-9]+$/.test(context.source))
      ? SOURCE.rawJSON(context.source)
      : value,
  );
}

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value) && !SOURCE.isRawJSON(value);
}

function object(value: unknown): Json {
  if (!isObject(value)) throw new Unreadable("the body is not a JSON object");
  return value;
}

/** An own member, as Python's dict.get reads it: undefined when absent. */
function get(holder: Json, key: string): unknown {
  return Object.prototype.hasOwnProperty.call(holder, key) ? holder[key] : undefined;
}

/** A member that Python reads with a default: the default only when absent. */
function getOr(holder: Json, key: string, fallback: unknown): unknown {
  return Object.prototype.hasOwnProperty.call(holder, key) ? holder[key] : fallback;
}

function present(value: unknown): boolean {
  return value !== undefined && value !== null;
}

/**
 * A value that Python hashes, as a dict key or in a set test: an object or an
 * array is no value the API writes there, and Python cannot hash it.
 */
function hashable(value: unknown): unknown {
  if (typeof value === "object" && value !== null && !SOURCE.isRawJSON(value)) {
    throw new Unreadable("an object or array stands where the API writes a value");
  }
  return value;
}

/** An integer as Python's isinstance(value, int) sees it, booleans included, exactly. */
function integral(value: unknown): bigint | null {
  if (typeof value === "boolean") return BigInt(Number(value));
  if (typeof value === "number") return Number.isInteger(value) ? BigInt(value) : null;
  if (SOURCE.isRawJSON(value)) {
    const text = (value as { rawJSON: string }).rawJSON;
    return /^-?[0-9]+$/.test(text) ? BigInt(text) : null;
  }
  return null;
}

/** A number written back: exact beyond 2^53, as Python's integers are. */
function written(value: bigint): unknown {
  const number = Number(value);
  return Number.isSafeInteger(number) ? number : SOURCE.rawJSON(value.toString());
}

/** A value as Python compares it: numbers by value, so 1, 1.0 and true are one key. */
function canon(value: unknown): unknown {
  hashable(value);
  if (value === undefined || value === null) return null;
  const exact = integral(value);
  if (exact !== null) return ["int", exact.toString()];
  if (SOURCE.isRawJSON(value)) {
    const number = Number((value as { rawJSON: string }).rawJSON);
    return Number.isInteger(number) ? ["int", BigInt(number).toString()] : ["float", String(number)];
  }
  return ["str", value];
}

/** A key that Python's dict would treat as the same key for equal values. */
function key(...values: unknown[]): string {
  return JSON.stringify(values.map(canon));
}

/** A map whose keys compare as Python's dict compares them, keeping each first key as written. */
class Keyed<V> {
  private readonly entries = new Map<string, [unknown, V]>();

  get(index: unknown): V | undefined {
    return this.entries.get(key(index))?.[1];
  }

  set(index: unknown, value: V): void {
    const id = key(index);
    const found = this.entries.get(id);
    if (found === undefined) this.entries.set(id, [index, value]);
    else found[1] = value;
  }

  delete(index: unknown): void {
    this.entries.delete(key(index));
  }

  get size(): number {
    return this.entries.size;
  }

  keys(): unknown[] {
    return [...this.entries.values()].map(([index]) => index);
  }

  values(): V[] {
    return [...this.entries.values()].map(([, value]) => value);
  }
}

function points(text: string): string[] {
  return Array.from(text);
}

/** The length of text in code points. */
function size(text: string): number {
  return points(text).length;
}

/** The first count code points of text. */
function head(text: string, count: number): string {
  return points(text).slice(0, count).join("");
}

function half(texts: readonly string[]): number {
  return Math.floor(texts.reduce((total, text) => total + size(text), 0) / 2);
}

interface Stop {
  /** The Chat Completions finish reason. */
  readonly finish: string;
  /** The Responses incomplete reason. */
  readonly reason: string;
  /** How many code points of the text it keeps. */
  readonly keep: (texts: readonly string[]) => number;
}

const STOPS: ReadonlyMap<string, Stop> = new Map([
  ["content_filter", { finish: "content_filter", reason: "content_filter", keep: () => 0 }],
  ["truncate", { finish: "length", reason: "max_output_tokens", keep: half }],
]);

// Responses output items that ask the client to run a tool.
const CALLS: ReadonlySet<unknown> = new Set(["function_call", "custom_tool_call"]);

const ENCODER = new TextEncoder();

function json(text: Uint8Array): string {
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(text);
  } catch {
    throw new Unreadable("the body is not UTF-8");
  }
}

function utf8(text: Uint8Array): string {
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(text);
  } catch {
    throw new Unreadable("the body is not UTF-8");
  }
}

/**
 * @internal The body as fault rewrites it; Unreadable if it is not a result of
 * api. Without a fault, the body as a rewrite serializes it unchanged, to tell
 * whether a rewrite changed anything.
 */
export function rewritten(fault: string | null, api: Api, media: string, body: Uint8Array): Uint8Array {
  const type = (media.split(";")[0] ?? "").trim().toLowerCase();
  if (fault === null) {
    if (type === "application/json") return ENCODER.encode(JSON.stringify(object(parse(json(body)))));
    return ENCODER.encode(split(utf8(body)).map((text) => `${new Block(text).toString()}\n\n`).join(""));
  }
  const stop = STOPS.get(fault);
  if (type === "application/json") {
    const document = object(parse(json(body)));
    if (stop !== undefined) {
      if (api === "chat") completion(document, stop);
      else answer(document, stop);
    } else if (api === "chat") {
      malformedCompletion(document);
    } else {
      malformedResponse(document);
    }
    return ENCODER.encode(JSON.stringify(document));
  }
  if (type === "text/event-stream") {
    const blocks = split(utf8(body)).map((text) => new Block(text));
    if (stop !== undefined) {
      if (api === "chat") chunks(blocks, stop);
      else events(blocks, stop);
    } else if (api === "chat") {
      malformedChunks(blocks);
    } else {
      malformedEvents(blocks);
    }
    return ENCODER.encode(
      blocks
        .filter((block) => block.kept)
        .map((block) => `${block.toString()}\n\n`)
        .join(""),
    );
  }
  throw new Unreadable(`a ${type || "untyped"} body is not a ${api} result`);
}

function completion(document: Json, stop: Stop): void {
  const choices = get(document, "choices");
  if (!Array.isArray(choices)) throw new Unreadable("a Chat Completions result has choices");
  for (const choice of choices) {
    const message = get(object(choice), "message");
    if (isObject(message)) {
      const content = get(message, "content");
      if (typeof content === "string") message["content"] = head(content, stop.keep([content]));
      delete message["tool_calls"];
      delete message["function_call"];
    }
    (choice as Json)["finish_reason"] = stop.finish;
  }
}

/** The output text parts of a message item. */
function parts(item: Json): Json[] {
  const content = get(item, "content");
  return (Array.isArray(content) ? content : []).filter(
    (part): part is Json =>
      isObject(part) && get(part, "type") === "output_text" && typeof get(part, "text") === "string",
  );
}

function answer(document: Json, stop: Stop): Json {
  const output = get(document, "output");
  if (!Array.isArray(output)) throw new Unreadable("a Responses result has output");
  const items = output.filter((item) => !CALLS.has(hashable(get(object(item), "type")))) as Json[];
  const texts = items
    .filter((item) => get(item, "type") === "message")
    .flatMap((item) => parts(item).map((part) => part["text"] as string));
  let budget = stop.keep(texts);
  for (const item of items) {
    let shortened = false;
    for (const part of get(item, "type") === "message" ? parts(item) : []) {
      const text = part["text"] as string;
      const kept = head(text, budget);
      budget -= size(kept);
      shortened ||= kept !== text;
      part["text"] = kept;
    }
    if (shortened) item["status"] = "incomplete";
  }
  document["output"] = items;
  document["status"] = "incomplete";
  document["incomplete_details"] = { reason: stop.reason };
  return document;
}

function split(text: string): string[] {
  return text
    .replace(/\r\n/g, "\n")
    .replace(/\r/g, "\n")
    .split("\n\n")
    .filter((block) => /[^\n]/.test(block));
}

function stripNewlines(text: string): string {
  return text.replace(/^\n+|\n+$/g, "");
}

/** One server-sent event: its lines, and its data as a JSON object if it is one. */
class Block {
  readonly lines: readonly string[];
  kept = true;
  readonly data: Json | null;
  readonly type: unknown;

  constructor(text: string) {
    this.lines = stripNewlines(text).split("\n");
    const data = this.lines
      .filter((line) => line.startsWith("data:"))
      .map((line) => (line.startsWith("data: ") ? line.slice(6) : line.slice(5)))
      .join("\n");
    let parsed: unknown = null;
    try {
      parsed = parse(data);
    } catch {
      parsed = null;
    }
    this.data = isObject(parsed) ? parsed : null;
    this.type = this.data === null ? null : (get(this.data, "type") ?? null);
  }

  toString(): string {
    if (this.data === null) return this.lines.join("\n");
    const lines: string[] = [];
    for (const line of this.lines) {
      if (line.startsWith("data:")) {
        if (!lines.some((kept) => kept.startsWith("data:"))) lines.push(`data: ${JSON.stringify(this.data)}`);
      } else if (line.startsWith("event:") && line.slice(6).trim() === this.type) {
        lines.push(`event: ${String(get(this.data, "type"))}`);
      } else {
        lines.push(line);
      }
    }
    return lines.join("\n");
  }
}

function choicesOf(block: Block): Json[] {
  const choices = block.data === null ? undefined : get(block.data, "choices");
  return Array.isArray(choices) ? choices.filter(isObject) : [];
}

function deltaOf(choice: Json): Json {
  const delta = get(choice, "delta");
  return isObject(delta) ? delta : {};
}

/** Chat Completions chunks: the kept part of each choice's deltas, then the stop. */
function chunks(blocks: Block[], stop: Stop): void {
  if (!blocks.some((block) => block.data !== null && Array.isArray(get(block.data, "choices")))) {
    throw new Unreadable("a Chat Completions stream has choices");
  }
  const texts = new Keyed<string[]>();
  for (const block of blocks) {
    for (const choice of choicesOf(block)) {
      const content = get(deltaOf(choice), "content");
      if (typeof content === "string") {
        const index = getOr(choice, "index", 0);
        const found = texts.get(index);
        if (found === undefined) texts.set(index, [content]);
        else found.push(content);
      }
    }
  }
  const budget = new Keyed<number>();
  for (const index of texts.keys()) budget.set(index, stop.keep(texts.get(index) as string[]));
  const open = new Keyed<null>();
  let last: Json | null = null;
  for (const block of blocks) {
    for (const choice of choicesOf(block)) {
      const index = getOr(choice, "index", 0);
      if (open.get(index) === undefined) open.set(index, null);
      const delta = deltaOf(choice);
      const content = get(delta, "content");
      if (typeof content === "string") {
        const kept = head(content, budget.get(index) ?? 0);
        budget.set(index, (budget.get(index) ?? 0) - size(kept));
        delta["content"] = kept;
      }
      delete delta["tool_calls"];
      delete delta["function_call"];
      if (present(get(choice, "finish_reason"))) {
        choice["finish_reason"] = stop.finish;
        open.delete(index);
      }
      last = block.data;
    }
  }
  if (open.size === 0 || last === null) return;
  const final = Object.fromEntries(
    Object.entries(last).filter(([name]) => name !== "choices" && name !== "usage"),
  ) as Json;
  final["choices"] = open.keys().map((index) => ({ index, delta: {}, finish_reason: stop.finish }));
  const ending = new Block(`data: ${JSON.stringify(final)}`);
  const done = blocks.findIndex((block) => block.data === null && block.toString().includes("[DONE]"));
  blocks.splice(done === -1 ? blocks.length : done, 0, ending);
}

/** Responses events: no function calls, the kept part of the text, then incomplete. */
function events(blocks: Block[], stop: Stop): void {
  if (!blocks.some((block) => typeof block.type === "string" && block.type.startsWith("response."))) {
    throw new Unreadable("a Responses stream has response events");
  }
  const dropped = new Set<string>();
  for (const block of blocks) {
    const data = block.data;
    if (data !== null && block.type === "response.output_item.added") {
      const item = get(data, "item");
      const index = integral(get(data, "output_index"));
      if (isObject(item) && CALLS.has(hashable(get(item, "type")))) {
        if (index === null) throw new Unreadable("a function call event has no output index");
        dropped.add(index.toString());
      }
    }
  }
  let budget = stop.keep(
    blocks
      .filter((block) => block.data !== null && block.type === "response.output_text.delta")
      .map((block) => get(block.data as Json, "delta"))
      .filter((delta): delta is string => typeof delta === "string"),
  );
  const kept = new Map<string, string>();
  for (const block of blocks) {
    const data = block.data;
    if (data === null) continue;
    const index = get(data, "output_index");
    const value = canon(index);
    if (Array.isArray(value) && value[0] === "int" && dropped.has(value[1] as string)) {
      block.kept = false;
      continue;
    }
    const exact = integral(index);
    if (exact !== null) {
      data["output_index"] = written(exact - BigInt([...dropped].filter((d) => BigInt(d) < exact).length));
    }
    // The original index and the content index, hashed only where Python keys by them.
    const at = (): string => key(index, get(data, "content_index"));
    if (block.type === "response.output_text.delta" && typeof get(data, "delta") === "string") {
      const delta = head(data["delta"] as string, budget);
      budget -= size(delta);
      data["delta"] = delta;
      const slot = at();
      kept.set(slot, (kept.get(slot) ?? "") + delta);
    } else if (block.type === "response.output_text.done") {
      data["text"] = kept.get(at()) ?? "";
    } else if (block.type === "response.content_part.done") {
      const part = get(data, "part");
      if (isObject(part) && get(part, "type") === "output_text") part["text"] = kept.get(at()) ?? "";
    } else if (block.type === "response.output_item.done") {
      const item = get(data, "item");
      if (isObject(item) && get(item, "type") === "message") {
        let shortened = false;
        const content = get(item, "content");
        (Array.isArray(content) ? content : []).forEach((part: unknown, position) => {
          if (isObject(part) && get(part, "type") === "output_text") {
            const text = kept.get(key(index, position)) ?? "";
            shortened ||= text !== get(part, "text");
            part["text"] = text;
          }
        });
        if (shortened) item["status"] = "incomplete";
      }
    } else if (block.type === "response.completed" || block.type === "response.incomplete") {
      data["type"] = "response.incomplete";
      data["response"] = answer(object(get(data, "response")), stop);
    }
  }
}

/** The first half of a tool call's arguments, by code points. */
function broken(text: string): string {
  return head(text, half([text]));
}

/**
 * The functions of a Chat Completions message or delta with string arguments,
 * keyed by tool call index; the legacy function call has key null.
 */
function functionsOf(holder: Json): Array<[unknown, Json]> {
  const calls = get(holder, "tool_calls");
  const found: Array<[unknown, unknown]> = (Array.isArray(calls) ? calls : [])
    .filter(isObject)
    .map((call) => [getOr(call, "index", 0), get(call, "function")]);
  found.push([null, get(holder, "function_call")]);
  return found.filter(
    (pair): pair is [unknown, Json] => isObject(pair[1]) && typeof get(pair[1], "arguments") === "string",
  );
}

function malformedCompletion(document: Json): void {
  const choices = get(document, "choices");
  if (!Array.isArray(choices)) throw new Unreadable("a Chat Completions result has choices");
  for (const choice of choices) {
    const message = get(object(choice), "message");
    for (const [, fn] of isObject(message) ? functionsOf(message) : []) {
      fn["arguments"] = broken(fn["arguments"] as string);
    }
  }
}

function malformedResponse(document: Json): void {
  const output = get(document, "output");
  if (!Array.isArray(output)) throw new Unreadable("a Responses result has output");
  for (const item of output) {
    if (isObject(item) && get(item, "type") === "function_call" && typeof get(item, "arguments") === "string") {
      item["arguments"] = broken(item["arguments"] as string);
    }
  }
}

/** Chat Completions chunks: half of each tool call's argument deltas. */
function malformedChunks(blocks: Block[]): void {
  if (!blocks.some((block) => block.data !== null && Array.isArray(get(block.data, "choices")))) {
    throw new Unreadable("a Chat Completions stream has choices");
  }
  const fragments = blocks.flatMap((block) =>
    choicesOf(block).flatMap((choice) =>
      functionsOf(deltaOf(choice)).map(([call, fn]) => [key(getOr(choice, "index", 0), call), fn] as const),
    ),
  );
  const texts = new Map<string, string[]>();
  for (const [at, fn] of fragments) texts.set(at, [...(texts.get(at) ?? []), fn["arguments"] as string]);
  const budget = new Map([...texts].map(([at, pieces]) => [at, half(pieces)]));
  for (const [at, fn] of fragments) {
    const kept = head(fn["arguments"] as string, budget.get(at) as number);
    budget.set(at, (budget.get(at) as number) - size(kept));
    fn["arguments"] = kept;
  }
}

/** Responses events: half of each function call's argument deltas, repeated by its done events and the final response. */
function malformedEvents(blocks: Block[]): void {
  if (!blocks.some((block) => typeof block.type === "string" && block.type.startsWith("response."))) {
    throw new Unreadable("a Responses stream has response events");
  }
  const deltas = blocks
    .filter(
      (block) =>
        block.data !== null &&
        block.type === "response.function_call_arguments.delta" &&
        typeof get(block.data, "delta") === "string",
    )
    .map((block) => block.data as Json);
  const texts = new Map<string, string[]>();
  for (const data of deltas) {
    const at = key(get(data, "output_index"));
    texts.set(at, [...(texts.get(at) ?? []), data["delta"] as string]);
  }
  const budget = new Map([...texts].map(([at, pieces]) => [at, half(pieces)]));
  for (const data of deltas) {
    const at = key(get(data, "output_index"));
    const kept = head(data["delta"] as string, budget.get(at) as number);
    budget.set(at, (budget.get(at) as number) - size(kept));
    data["delta"] = kept;
  }
  for (const block of blocks) {
    const event = block.data;
    if (event === null) continue;
    if (block.type === "response.function_call_arguments.done") {
      if (typeof get(event, "arguments") === "string") event["arguments"] = broken(event["arguments"] as string);
    } else if (block.type === "response.output_item.done") {
      const item = get(event, "item");
      if (isObject(item)) malformedResponse({ output: [item] });
    } else if (block.type === "response.completed" || block.type === "response.incomplete") {
      malformedResponse(object(get(event, "response")));
    }
  }
}
