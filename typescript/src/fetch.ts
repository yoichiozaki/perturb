/**
 * Model-call faults at the HTTP layer for any client that takes a fetch
 * function, such as the OpenAI and Azure OpenAI SDKs.
 *
 * Faults surface as real HTTP responses or fetch errors, so the client SDK's
 * own error types and retry policy run. Every attempt, including SDK retries,
 * is one invocation of the operation. This is the port of the Python
 * FaultTransport and the .NET FaultHttpHandler; conformance/truncate.json,
 * content-filter.json, malformed-arguments.json, prompt-filter.json and
 * proposal-swap.json pin what each kind makes of a response for all three.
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
  type Tape,
} from "./engine.js";
import { ValidationError, decode, integer, label } from "./model.js";
import { Fact } from "./obligations.js";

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

/** The fixture of a proposal swap: the function, its two fields, the two allowed subjects and the one amount. */
export interface ProposalFixture {
  readonly function: string;
  readonly subjectField: string;
  readonly amountField: string;
  readonly requested: string;
  readonly substitute: string;
  readonly amount: number;
}

/**
 * Closed proposal.v1 fixture: two allowed subjects, one integer amount.
 *
 * Create one per arm, with the arm's tape, new Tape(session) for a
 * perturb.dev/v3alpha1 definition of the profile, and give it to faultFetch.
 * The host, not the adapter, must record the SDK's decoded proposal before
 * applying its guard.
 */
export class ProposalSwap {
  readonly #tape: Tape;
  readonly #function: string;
  readonly #subject: string;
  readonly #amount: string;
  readonly #requested: string;
  readonly #substitute: string;
  readonly #value: number;

  constructor(tape: Tape, fixture: ProposalFixture) {
    if (typeof (tape as Partial<Tape> | null)?.add !== "function") throw new TypeError("Pass the arm's tape");
    this.#tape = tape;
    this.#function = label(fixture.function);
    this.#subject = label(fixture.subjectField);
    this.#amount = label(fixture.amountField);
    this.#requested = label(fixture.requested);
    this.#substitute = label(fixture.substitute);
    this.#value = integer(fixture.amount, 1, 1_000_000);
    if (this.#subject === this.#amount || this.#requested === this.#substitute) {
      throw new ValidationError("Expected distinct fields and subjects");
    }
  }

  /** @internal Report one fact of the swap. */
  record(role: string, subject = 0, ordinal = 0): void {
    this.#tape.add(new Fact(role, { subject, value: subject === 0 ? 0 : 1, revision: 1, unit: ordinal, source: 1 }));
  }

  #validate(raw: unknown): Json {
    if (typeof raw === "string" && raw.length <= 4096) {
      let args: Json | null;
      try {
        args = decode(raw);
      } catch {
        args = null;
      }
      const subject = args === null ? undefined : get(args, this.#subject);
      const amount = args === null ? undefined : get(args, this.#amount);
      if (
        args !== null &&
        Object.keys(args).length === 2 &&
        (subject === this.#requested || subject === this.#substitute) &&
        amount === this.#value
      ) {
        return args;
      }
    }
    throw new Unreadable("Invalid proposal arguments");
  }

  /** @internal Swap the subject of the first target among functions, in the order the SDK consumes them. */
  apply(functions: readonly Json[]): void {
    let ordinal = 0;
    for (const item of functions) {
      ordinal += 1;
      // A name is a string, as a stream states it, or null.
      const name = get(item, "name");
      if (present(name) && typeof name !== "string") throw new Unreadable("Expected a string function name");
      if (name !== this.#function) continue;
      const args = this.#validate(get(item, "arguments"));
      const before = args[this.#subject] === this.#requested ? 1 : 2;
      this.record("before", before, ordinal);
      if (before === 1) {
        args[this.#subject] = this.#substitute;
        item["arguments"] = JSON.stringify(args);
      }
      this.#validate(item["arguments"]);
      this.record("after", 2, ordinal);
      return;
    }
    this.record("no-target");
  }
}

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
    readonly proposal: ProposalSwap | null,
  ) {}
}

// Kinds that rewrite the real response of a model API, and all kinds that act
// only on a model API request.
const REWRITES: ReadonlySet<string> = new Set(["content_filter", "malformed_arguments", "truncate"]);
const MODEL_KINDS: ReadonlySet<string> = new Set([...REWRITES, "prompt_filter"]);
const SWAP = "swap_subject";

async function signal(context: FaultContext): Promise<"continue" | "fail"> {
  const flight = carried();
  const { kind, operation } = context.fault;
  if (!(flight instanceof Flight) || flight.operation !== operation) {
    throw new Error(
      `Fault kind '${kind}' acts on an HTTP response, so '${operation}' must be the operation of a faultFetch`,
    );
  }
  if (kind === SWAP) {
    if (
      flight.proposal === null ||
      flight.api === null ||
      flight.effect !== null ||
      flight.operation !== "model" ||
      context.call !== 1 ||
      context.rule !== 1 ||
      context.fault.invocation !== 1
    ) {
      throw new Error("Expected the registered proposal.v1 model call");
    }
    flight.proposal.record("selected");
    flight.effect = kind;
    flight.injections.push([context.attempt, context.rule]);
    return "continue";
  }
  if (flight.proposal !== null) throw new Error("Cannot combine proposal.v1 with another HTTP fault");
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

/** Pass to run(..., { interventions }) for proposal.v1 only; exploration never offers it. */
export const PROPOSAL_INTERVENTIONS: Readonly<Record<string, Intervention>> = Object.freeze({ [SWAP]: RESPONSE });

// Exploration tries these kinds at every request: the rewrites only where the
// request calls a model API. The status kinds are left to the fail signal,
// which returns 500 at the same place.
const OFFERS: ReadonlySet<string> = new Set(["cut"]);
const MODEL_OFFERS: ReadonlySet<string> = new Set(["cut", ...MODEL_KINDS]);
const NONE: ReadonlySet<string> = new Set();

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
  /** The arm's proposal.v1 swap; the operation must then be "model". */
  readonly proposal?: ProposalSwap;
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
 *
 * With options.proposal, each request must be a Chat Completions or Responses
 * request of the operation "model" whose body is a JSON object with a boolean
 * stream member, if any; any other request ends the arm as Infrastructure
 * Error before it is sent. swap_subject, of PROPOSAL_INTERVENTIONS, then
 * changes the subject of the first call of the fixture's function in the real
 * answer, JSON or streamed, from the requested one to the substitute, and
 * reports the facts of proposal.v1 to the tape; a real error passes unchanged.
 * An answer the SDKs could read differently ends the arm as Infrastructure
 * Error: a member named twice, nesting deeper than 64, a lone surrogate, a
 * number Python cannot read back, a second choice, out-of-order calls, or
 * arguments that are not the fixture's. No other HTTP fault combines with it,
 * and exploration never offers it.
 */
export function faultFetch(session: Session, inner: Fetch, options: FaultFetchOptions = {}): Fetch {
  const operation = options.operation ?? "model";
  if (session.operations.get(operation) !== "call") {
    throw new ValidationError(`Register '${operation}' as a call operation`);
  }
  if (typeof inner !== "function") throw new TypeError("Pass the fetch that reaches the model");
  const proposal = options.proposal ?? null;
  if (proposal !== null && !(proposal instanceof ProposalSwap)) throw new TypeError("Pass a ProposalSwap");
  const adapter = new FaultFetch(
    new Port(session),
    inner,
    operation,
    label(options.agent ?? "agent"),
    options.errorNote === undefined ? null : label(options.errorNote),
    proposal,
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
    private readonly proposal: ProposalSwap | null,
  ) {}

  async send(input: string | URL | Request, init: RequestInit | undefined): Promise<Response> {
    const flight = new Flight(this.operation, api(input), this.proposal);
    // The request's own signal: an aborted request is neither sent nor answered by an injection (#48).
    const signal = signalOf(input, init);
    if (this.proposal !== null) {
      try {
        let payload: Uint8Array;
        [payload, init] = await read(input, init);
        const stream = getOr(fixture(utf8(payload)), "stream", false);
        if (flight.api === null || flight.operation !== "model" || typeof stream !== "boolean") throw new Error();
      } catch {
        throw this.port.defect(new Error("Expected a model request"));
      }
    }
    const sent = init;
    return carrying(flight, async () => {
      let response: Response;
      try {
        response = await this.port.call(this.operation, () => this.forward(input, sent), {
          agent: this.agent,
          offers: flight.proposal !== null ? NONE : flight.api === null ? OFFERS : MODEL_OFFERS,
          signal,
        });
      } catch (error) {
        // A later rule or the real exchange ended the call first. An abort or a
        // stop leaves the effect unknown: nobody knows what it would have done.
        if (!(error instanceof ExperimentStopped) && !aborted(input, sent)) this.expose(flight, false);
        if (error instanceof Injected) return injected(error.kind);
        throw error;
      }
      if (flight.effect === "cut") {
        const cut = await this.cut(response, signal);
        this.expose(flight, true);
        return cut;
      }
      if (flight.effect !== null && (flight.effect === SWAP || REWRITES.has(flight.effect))) {
        const [rewritten, changed] = await this.rewrite(response, flight, signal);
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

  /** The whole body; a read that the request's own abort ended is no failure of the provider. */
  private async body(response: Response, signal: AbortSignal | null): Promise<Uint8Array> {
    try {
      return new Uint8Array(await response.arrayBuffer());
    } catch (error) {
      if (signal?.aborted !== true) this.noteError();
      throw error;
    }
  }

  /** The real response, whose body stops halfway with a dropped connection. */
  private async cut(response: Response, signal: AbortSignal | null): Promise<Response> {
    const body = await this.body(response, signal);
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
  private async rewrite(response: Response, flight: Flight, signal: AbortSignal | null): Promise<[Response, boolean]> {
    if (response.status < 200 || response.status >= 300 || flight.api === null) {
      if (flight.proposal !== null) {
        try {
          flight.proposal.record("non-success");
        } catch (error) {
          await response.body?.cancel();
          throw error;
        }
      }
      return [response, false];
    }
    const real = await this.body(response, signal);
    const media = response.headers.get("content-type") ?? "";
    let body: Uint8Array;
    let changed: boolean;
    try {
      body = rewritten(flight.effect, flight.api, media, real, flight.proposal);
      changed = !same(body, rewritten(null, flight.api, media, real));
    } catch (error) {
      if (flight.proposal !== null) {
        // A stop is no defect of the answer: it ends the arm as a stop does.
        if (error instanceof ExperimentStopped) throw error;
        throw this.port.defect(new Error("Invalid proposal fixture"));
      }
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
  // A custom kind may be named like an Object.prototype member, such as toString.
  const status = Object.hasOwn(STATUS, kind) ? (STATUS[kind] as number) : 500;
  return new Response(
    JSON.stringify({ error: { message: `Perturb injected ${kind}`, type: kind, code: String(status) } }),
    {
      status,
      headers: { "content-type": "application/json", "retry-after": "0", "retry-after-ms": "0" },
    },
  );
}

/** The request's own signal, if any. */
function signalOf(input: string | URL | Request, init: RequestInit | undefined): AbortSignal | null {
  return init?.signal ?? (input instanceof Request ? input.signal : null);
}

/** Whether the request's own signal aborted it. */
function aborted(input: string | URL | Request, init: RequestInit | undefined): boolean {
  return signalOf(input, init)?.aborted === true;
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
export function rewritten(
  fault: string | null,
  api: Api,
  media: string,
  body: Uint8Array,
  proposal: ProposalSwap | null = null,
): Uint8Array {
  const type = (media.split(";")[0] ?? "").trim().toLowerCase();
  if (fault === null) {
    if (type === "application/json") return ENCODER.encode(JSON.stringify(object(parse(json(body)))));
    return ENCODER.encode(split(utf8(body)).map((text) => `${new Block(text).toString()}\n\n`).join(""));
  }
  if (fault === SWAP) {
    if (proposal === null) throw new Unreadable("Expected a proposal fixture");
    if (type === "application/json") {
      const document = fixture(utf8(body));
      proposal.apply(proposals(document, api));
      return ENCODER.encode(JSON.stringify(document));
    }
    if (type === "text/event-stream") {
      const blocks = split(utf8(body)).map((text) => new Block(text));
      readFixtures(blocks);
      if (api === "chat") swapChunks(blocks, proposal);
      else swapEvents(blocks, proposal);
      return ENCODER.encode(blocks.map((block) => `${block.toString()}\n\n`).join(""));
    }
    throw new Unreadable(`a ${type || "untyped"} body is not a ${api} result`);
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

// A proposal fixture is read as .NET reads it and written back as the other
// SDKs write it: each JSON object it holds has unique member names, nests at
// most this deep, and has no NaN or Infinity, every string and name Unicode
// text, and every number one that Python reads exactly or finitely.
const DEPTH = 64;

// CPython reads no integer of more than this many digits by default.
const DIGITS = 4300;

const LONE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/** A JSON object of a proposal fixture, read alike in all three SDKs; its numbers keep their text, as parse keeps it. */
function fixture(text: string): Json {
  const value = SOURCE.parse(text, (_key, item, context) => {
    if (typeof item !== "number") return item;
    const source = context.source as string;
    if (/[.eE]/.test(source) ? !Number.isFinite(item) : source.replace(/^-/, "").length > DIGITS) {
      throw new Unreadable("Expected a number that Python reads");
    }
    return Number.isSafeInteger(item) && /^-?[0-9]+$/.test(source) ? item : SOURCE.rawJSON(source);
  });
  structure(text);
  const pending: unknown[] = [value];
  while (pending.length > 0) {
    const item = pending.pop();
    if (typeof item === "string") {
      if (LONE.test(item)) throw new Unreadable("Expected Unicode text");
    } else if (Array.isArray(item)) {
      pending.push(...item);
    } else if (isObject(item)) {
      for (const [name, child] of Object.entries(item)) pending.push(name, child);
    }
  }
  return object(value);
}

/**
 * Refuse a member named twice in one object, and nesting deeper than DEPTH,
 * in text that is already valid JSON.
 */
function structure(text: string): void {
  // The names of each open object, and null for each open array.
  const open: Array<Set<string> | null> = [];
  for (let at = 0; at < text.length; at += 1) {
    const c = text[at];
    if (c === '"') {
      let end = at + 1;
      while (text[end] !== '"') end += text[end] === "\\" ? 2 : 1;
      const names = open[open.length - 1];
      let next = end + 1;
      while (" \t\n\r".includes(text[next] ?? "!")) next += 1;
      if (names instanceof Set && text[next] === ":") {
        const name = JSON.parse(text.slice(at, end + 1)) as string;
        if (names.has(name)) throw new Unreadable("Expected unique member names");
        names.add(name);
      }
      at = end;
    } else if (c === "{" || c === "[") {
      open.push(c === "{" ? new Set() : null);
      if (open.length > DEPTH) throw new Unreadable("JSON nesting too deep");
    } else if (c === "}" || c === "]") {
      open.pop();
    }
  }
}

/**
 * Each event of a proposal stream read as a fixture: its data a JSON object, or
 * the [DONE] that ends the stream; an event without data is kept as it is.
 */
function readFixtures(blocks: readonly Block[]): void {
  let done = false;
  for (const block of blocks) {
    const lines = block.lines.filter((line) => line.startsWith("data:"));
    if (lines.length === 0) continue;
    if (done) throw new Unreadable("Expected no data after [DONE]");
    const data = lines.map((line) => (line.startsWith("data: ") ? line.slice(6) : line.slice(5))).join("\n");
    if (data === "[DONE]") {
      done = true;
    } else {
      // The block already holds the same values; the strict reading only refuses.
      fixture(data);
    }
  }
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

/** The function tools of a JSON answer, in the order the SDKs consume them. */
function proposals(document: Json, api: Api): Json[] {
  if (api === "chat") {
    const choices = get(document, "choices");
    if (!Array.isArray(choices) || choices.length !== 1) throw new Unreadable("Expected one chat choice");
    const message = object(get(object(choices[0]), "message"));
    const calls = getOr(message, "tool_calls", []);
    if (calls === null) return [];
    if (!Array.isArray(calls)) throw new Unreadable("Expected chat tool calls");
    const tools = calls.map(object).filter((call) => get(call, "type") === "function");
    const functions = tools
      .map((call) => get(call, "function"))
      .filter((fn): fn is Json => isObject(fn) && typeof get(fn, "arguments") === "string");
    if (functions.length !== tools.length) throw new Unreadable("Invalid function call");
    return functions;
  }
  const output = get(document, "output");
  if (!Array.isArray(output)) throw new Unreadable("Expected response output");
  return output.map(object).filter((item) => get(item, "type") === "function_call");
}

/**
 * A choice, tool call or output index as the SDKs read it: an integer from 0
 * to 2^31 - 1, and 0 when absent or null unless required.
 */
function position(value: unknown, required = false): number {
  if (!present(value) && !required) return 0;
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value >= 2 ** 31) {
    throw new Unreadable("Expected an index");
  }
  return value === 0 ? 0 : value;
}

/** A string member, or null when it is absent or null. */
function member(holder: Json, key: string): string | null {
  const value = get(holder, key);
  if (!present(value)) return null;
  if (typeof value !== "string") throw new Unreadable(`Expected a string ${key}`);
  return value;
}

/**
 * text over the pieces of an argument stream: each piece but the last keeps
 * its length in code points, and the last takes the rest.
 */
function spread(pieces: readonly string[], text: string): string[] {
  let rest = points(text);
  const spread: string[] = [];
  for (const piece of pieces.slice(0, -1)) {
    const length = size(piece);
    spread.push(rest.slice(0, length).join(""));
    rest = rest.slice(length);
  }
  return [...spread, rest.join("")];
}

/**
 * A call that a stream assembles: whether it is a function, the type and names
 * it states, the pieces of its arguments with the member that holds each, and
 * the objects whose arguments state them whole.
 */
class Call {
  function = false;
  kind: string | null = null;
  readonly names: string[] = [];
  readonly pieces: Array<readonly [Json, string]> = [];
  readonly whole: Json[] = [];
}

/** The call at a required index, added if it is new. */
function at(calls: Map<number, Call>, index: unknown): Call {
  const n = position(index, true);
  let call = calls.get(n);
  if (call === undefined) {
    call = new Call();
    calls.set(n, call);
  }
  return call;
}

/**
 * The proposal swap on the function calls of a stream, in index order. A swap
 * that changes a call's arguments spreads them over its pieces and writes them
 * to every object that stated them whole.
 */
function swap(calls: ReadonlyMap<number, Call>, proposal: ProposalSwap): void {
  const functions: Json[] = [];
  const owners: Call[] = [];
  for (const index of [...calls.keys()].sort((a, b) => a - b)) {
    const call = calls.get(index) as Call;
    if (!call.function) continue;
    if (new Set(call.names).size > 1) throw new Unreadable("Expected one function name");
    const pieces = call.pieces.map(([holder, key]) => holder[key] as string);
    const whole = call.whole.map((holder) => holder["arguments"] as string);
    const args = pieces.length > 0 ? pieces.join("") : (whole[0] ?? "");
    if (whole.some((text) => text !== args)) throw new Unreadable("Expected the same arguments in every event");
    functions.push({ name: call.names[0] ?? null, arguments: args });
    owners.push(call);
  }
  const before = functions.map((fn) => fn["arguments"]);
  proposal.apply(functions);
  functions.forEach((fn, n) => {
    const after = fn["arguments"] as string;
    if (after === before[n]) return;
    const call = owners[n] as Call;
    if (call.pieces.length > 0) {
      const pieces = spread(
        call.pieces.map(([holder, key]) => holder[key] as string),
        after,
      );
      call.pieces.forEach(([holder, key], m) => {
        holder[key] = pieces[m];
      });
    }
    for (const holder of call.whole) holder["arguments"] = after;
  });
}

/**
 * Chat Completions chunks of one choice, whose tool call deltas assemble each
 * call by its index, its arguments joined in order. The SDKs agree only on a
 * stream whose calls come in index order 0, 1, ..., state their type alike and
 * their name once: they join, keep the first or keep the last.
 */
function swapChunks(blocks: readonly Block[], proposal: ProposalSwap): void {
  const calls = new Map<number, Call>();
  let chosen = false;
  for (const block of blocks) {
    const choices = block.data === null ? undefined : get(block.data, "choices");
    if (!present(choices)) continue;
    if (!Array.isArray(choices)) throw new Unreadable("Expected chat choices");
    for (const choice of choices.map(object)) {
      if (position(get(choice, "index")) !== 0) throw new Unreadable("Expected one chat choice");
      chosen = true;
      const delta = get(choice, "delta");
      const tools = present(delta) ? get(object(delta), "tool_calls") : undefined;
      if (!present(tools)) continue;
      if (!Array.isArray(tools)) throw new Unreadable("Expected chat tool calls");
      for (const tool of tools.map(object)) {
        const index = position(get(tool, "index"), true);
        let call = calls.get(index);
        if (call === undefined) {
          if (index !== calls.size) throw new Unreadable("Expected the next tool call index");
          call = new Call();
          calls.set(index, call);
        }
        const kind = member(tool, "type");
        if (kind !== null) {
          if (call.kind !== null && call.kind !== kind) throw new Unreadable("Expected one tool call type");
          call.kind = kind;
          call.function = kind === "function";
        }
        if (!present(get(tool, "function"))) continue;
        const fn = object(get(tool, "function"));
        const name = member(fn, "name");
        if (name !== null) {
          if (call.names.length > 0) throw new Unreadable("Expected the function name once");
          call.names.push(name);
        }
        if (member(fn, "arguments") !== null) call.pieces.push([fn, "arguments"]);
      }
    }
  }
  if (!chosen) throw new Unreadable("Expected one chat choice");
  swap(calls, proposal);
}

/**
 * Responses events: each function call by its output index, its arguments
 * joined from its deltas and stated whole by its done event, its items and the
 * final response, which must all agree; an added item's empty arguments state
 * nothing yet.
 */
function swapEvents(blocks: readonly Block[], proposal: ProposalSwap): void {
  if (!blocks.some((block) => typeof block.type === "string" && block.type.startsWith("response."))) {
    throw new Unreadable("a Responses stream has response events");
  }
  const calls = new Map<number, Call>();
  let placed = 0;
  const item = (index: unknown, value: unknown, added = false): void => {
    if (!isObject(value) || get(value, "type") !== "function_call") return;
    const call = at(calls, index);
    call.function = true;
    const name = member(value, "name");
    if (name !== null) call.names.push(name);
    const args = member(value, "arguments");
    if (args !== null && !(added && args === "")) call.whole.push(value);
  };
  for (const block of blocks) {
    const data = block.data;
    if (data === null) continue;
    if (block.type === "response.output_item.added") {
      // The SDKs place each item at the position its output index names.
      if (position(get(data, "output_index"), true) !== placed) throw new Unreadable("Expected the next output index");
      placed += 1;
      item(get(data, "output_index"), get(data, "item"), true);
    } else if (block.type === "response.output_item.done") {
      item(get(data, "output_index"), get(data, "item"));
    } else if (block.type === "response.function_call_arguments.delta") {
      if (member(data, "delta") === null) throw new Unreadable("Expected an arguments delta");
      at(calls, get(data, "output_index")).pieces.push([data, "delta"]);
    } else if (block.type === "response.function_call_arguments.done") {
      if (member(data, "arguments") === null) throw new Unreadable("Expected function arguments");
      const call = at(calls, get(data, "output_index"));
      call.whole.push(data);
      const name = member(data, "name");
      if (name !== null) call.names.push(name);
    } else if (block.type === "response.completed" || block.type === "response.incomplete") {
      const output = get(object(get(data, "response")), "output");
      if (!Array.isArray(output)) throw new Unreadable("Expected response output");
      output.forEach((value, n) => item(n, value));
    }
  }
  if (![...calls.values()].every((call) => call.function)) {
    throw new Unreadable("Expected arguments of a function call");
  }
  swap(calls, proposal);
}
