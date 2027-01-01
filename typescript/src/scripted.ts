/**
 * A scripted model for offline experiments (ADR 0037, ADR 0084).
 *
 * `ScriptedModel.fetch` answers Chat Completions and Responses requests as a
 * model would, from a script: a function of what the model has seen so far
 * that returns its next tool call, several tool calls in one answer, or its
 * final answer. A client of the real SDK built on it, such as
 * `new OpenAI({ fetch: model.fetch })`, runs the SDK's own parsing, retries
 * and error handling, so faults on its HTTP traffic reach the agent as a real
 * model's would. `RecordedModel.fetch` answers from one arm of a distilled
 * script instead (ADR 0075). It imports no SDK and no module of the engine.
 */

/** A tool call the scripted model makes. */
export interface ToolCall {
  readonly name: string;
  readonly arguments?: Readonly<Record<string, unknown>>;
}

/**
 * What the model has seen when it is asked for its next step: `instructions`
 * (system and developer text), the user's `prompt`, each tool result so far as
 * [tool name, text], in order, and the names of the `tools` it is offered. A
 * result sent as a JSON string is read as the string.
 */
export class Turn {
  readonly results: readonly (readonly [string, string])[];
  readonly tools: readonly string[];

  constructor(
    readonly instructions: string,
    readonly prompt: string,
    results: readonly (readonly [string, string])[],
    tools: readonly string[],
  ) {
    this.results = Object.freeze(results.map(([name, text]) => Object.freeze([name, text] as const)));
    this.tools = Object.freeze([...tools]);
    Object.freeze(this);
  }

  /** How many times the model has called `tool` and seen its result. */
  called(tool: string): number {
    return this.results.filter(([name]) => name === tool).length;
  }

  /** The latest tool result, or null before any. */
  get last(): readonly [string, string] | null {
    return this.results.at(-1) ?? null;
  }
}

/**
 * The script's next step: a tool call, the tool calls of one answer, which a
 * framework may run at once (ADR 0067), or a final answer.
 */
export type Step = ToolCall | readonly ToolCall[] | string;
export type Script = (turn: Turn) => Step;

export interface ScriptedModelOptions {
  /** The model name the answers state; "scripted" by default. */
  readonly model?: string;
}

type Json = Record<string, unknown>;

/** A turn of a distilled script, as the engine's `RecordedTurn` states it. */
type ScriptTurn = readonly string[] | { readonly unordered: readonly string[] } | { readonly error: "provider" };

/** The arms of a distilled script, such as an `Experiment`'s `script`; the model needs no more of it. */
type ScriptArms = { readonly control: readonly ScriptTurn[]; readonly treatment: readonly ScriptTurn[] };

const isObject = (value: unknown): value is Json =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const str = (value: unknown): string | undefined => (typeof value === "string" ? value : undefined);

function text(content: unknown): string {
  if (Array.isArray(content)) {
    return content
      .filter(isObject)
      .map((part) => value(part["text"]))
      .join("");
  }
  return value(content);
}

function value(node: unknown): string {
  if (typeof node === "string") return node;
  return node === undefined || node === null ? "" : JSON.stringify(node);
}

/**
 * A tool result's text. Frameworks differ in whether they send a string result
 * as it is or as a JSON string; a script reads the string either way.
 */
function result(content: unknown): string {
  const found = text(content);
  if (found.length < 2 || !found.startsWith('"') || !found.endsWith('"')) return found;
  try {
    const parsed: unknown = JSON.parse(found);
    return typeof parsed === "string" ? parsed : found;
  } catch {
    return found;
  }
}

function toolCall(step: unknown): step is ToolCall {
  if (!isObject(step) || typeof step["name"] !== "string") return false;
  const args = step["arguments"];
  return args === undefined || isObject(args);
}

function kind(step: unknown): string {
  if (step === null) return "null";
  if (Array.isArray(step)) return "an array that is not of ToolCalls";
  return typeof step === "object" ? "an object that is not a ToolCall" : typeof step;
}

function messages(body: Json, key: string): Json[] {
  const list = body[key];
  return Array.isArray(list) ? list.filter(isObject) : [];
}

/**
 * Answer each Chat Completions or Responses request with the script's next
 * step. Create one per arm: like the service, it keeps the conversations of the
 * responses it returns, so a client may continue with `previous_response_id`.
 */
export class ScriptedModel {
  readonly #script: Script;
  readonly #model: string;
  readonly #stored = new Map<string, Json[]>();
  #requests = 0;

  constructor(script: Script, options: ScriptedModelOptions = {}) {
    if (typeof script !== "function") throw new TypeError("A scripted model needs a script function");
    const model = options.model ?? "scripted";
    if (typeof model !== "string") throw new TypeError("The model name is a string");
    this.#script = script;
    this.#model = model;
  }

  /** The requests the model has answered or refused. */
  get requests(): number {
    return this.#requests;
  }

  /** A `fetch` that answers as the model; pass it to the SDK's client. */
  readonly fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    init?.signal?.throwIfAborted();
    if (input instanceof Request) input.signal.throwIfAborted();
    const url = input instanceof Request ? input.url : String(input);
    const raw =
      init?.body !== undefined && init.body !== null
        ? await new Response(init.body).text()
        : input instanceof Request
          ? await input.text()
          : "";
    const body: unknown = JSON.parse(raw === "" ? "{}" : raw);
    if (!isObject(body)) throw new TypeError("A scripted model reads a JSON object");
    this.#requests += 1;
    const path = new URL(url).pathname;
    if (path.endsWith("/chat/completions")) return answer(200, this.#completion(body));
    if (path.endsWith("/responses")) return answer(200, this.#response(body));
    return answer(404, { error: { message: `No scripted route for ${path}` } });
  };

  #step(turn: Turn): readonly ToolCall[] | string {
    const step: unknown = this.#script(turn);
    if (typeof step === "string") return step;
    if (toolCall(step)) return [step];
    if (Array.isArray(step) && step.length > 0 && step.every(toolCall)) return [...step] as ToolCall[];
    throw new TypeError(`A script returns a ToolCall, a non-empty array of ToolCalls or a string, not ${kind(step)}`);
  }

  #completion(body: Json): Json {
    const history = messages(body, "messages");
    const names = new Map<string, string>();
    for (const message of history) {
      if (message["role"] !== "assistant" || !Array.isArray(message["tool_calls"])) continue;
      for (const call of message["tool_calls"].filter(isObject)) {
        const fn = isObject(call["function"]) ? call["function"] : {};
        names.set(str(call["id"]) ?? "", str(fn["name"]) ?? "");
      }
    }
    const results = history
      .filter((message) => message["role"] === "tool")
      .map((message) => [names.get(str(message["tool_call_id"]) ?? "") ?? "", result(message["content"])] as const);
    const turn = new Turn(
      history
        .filter((message) => message["role"] === "system" || message["role"] === "developer")
        .map((message) => text(message["content"]))
        .join(""),
      text(history.find((message) => message["role"] === "user")?.["content"]),
      results,
      messages(body, "tools").map((tool) => (isObject(tool["function"]) ? (str(tool["function"]["name"]) ?? "") : "")),
    );
    const step = this.#step(turn);
    return chatDocument(step, this.#requests, results.length, this.#model);
  }

  #response(body: Json): Json {
    const previous = str(body["previous_response_id"]);
    const items: Json[] = [];
    if (previous !== undefined) {
      const stored = this.#stored.get(previous);
      if (stored === undefined) throw new TypeError(`No stored response ${previous}`);
      items.push(...structuredClone(stored));
    }
    const input = body["input"];
    if (Array.isArray(input)) items.push(...structuredClone(input.filter(isObject)));
    else items.push({ type: "message", role: "user", content: structuredClone(input) });
    const names = new Map<string, string>();
    for (const item of items) {
      if (item["type"] === "function_call") names.set(str(item["call_id"]) ?? "", str(item["name"]) ?? "");
    }
    const turn = new Turn(
      (str(body["instructions"]) ?? "") +
        items
          .filter((item) => item["role"] === "system" || item["role"] === "developer")
          .map((item) => text(item["content"]))
          .join(""),
      text(items.find((item) => item["role"] === "user")?.["content"]),
      items
        .filter((item) => item["type"] === "function_call_output")
        .map((item) => [names.get(str(item["call_id"]) ?? "") ?? "", result(item["output"])] as const),
      messages(body, "tools")
        .filter((tool) => tool["type"] === "function")
        .map((tool) => str(tool["name"]) ?? ""),
    );
    let step = this.#step(turn);
    // A request that forbids tools, such as a framework settling tool results, gets a text answer.
    if (body["tool_choice"] === "none" && typeof step !== "string") step = "";
    const document = responsesDocument(step, this.#stored.size + 1, turn.results.length, this.#model);
    this.#stored.set(document["id"] as string, [...items, ...structuredClone(document["output"] as Json[])]);
    return document;
  }
}

/**
 * Answer a recorded model's requests from one arm of a distilled script
 * (ADR 0075): each request, of Chat Completions or Responses, gets the arm's
 * next recorded turn. A turn of tools asks for them in one answer, with the
 * arguments that `args` builds from each tool's name; an empty turn is an
 * empty text answer, and the last one, or any request after the last turn,
 * the answer "Done.", so the engine judges any divergence from the trace. A
 * recorded provider error answers 503, which the SDK retries at once. The
 * model never reads a request's body, so no prompt, tool output or
 * conversation reaches it.
 *
 * Every request takes the next turn, a retry too. Build the client on
 * `faultFetch(session, model.fetch, { errorNote: "provider_error" })`, which
 * records each attempt as its own model call and notes a provider error, as
 * the script counts them. Create one per arm.
 */
export class RecordedModel {
  readonly #turns: readonly ScriptTurn[];
  readonly #arguments: (name: string) => Readonly<Record<string, unknown>>;
  readonly #model: string;
  #next = 0;
  #calls = 0;
  #requests = 0;

  constructor(
    script: ScriptArms,
    args: (name: string) => Readonly<Record<string, unknown>>,
    options: { readonly arm: "control" | "treatment"; readonly model?: string },
  ) {
    if (
      !isObject(script) ||
      !Array.isArray(script["control"]) ||
      !Array.isArray(script["treatment"]) ||
      typeof args !== "function"
    ) {
      throw new TypeError("Pass a RecordedScript and a synthetic argument builder");
    }
    if (!isObject(options) || (options.arm !== "control" && options.arm !== "treatment")) {
      throw new TypeError("A recorded model needs a control or treatment arm");
    }
    const model = options.model ?? "scripted";
    if (typeof model !== "string") throw new TypeError("The model name is a string");
    this.#turns = script[options.arm];
    this.#arguments = args;
    this.#model = model;
  }

  /** The requests the model has answered or refused. */
  get requests(): number {
    return this.#requests;
  }

  /** A `fetch` that answers as the model; pass it to the SDK's client through `faultFetch`. */
  readonly fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    init?.signal?.throwIfAborted();
    if (input instanceof Request) input.signal.throwIfAborted();
    this.#requests += 1;
    const path = new URL(input instanceof Request ? input.url : String(input)).pathname;
    const chat = path.endsWith("/chat/completions");
    if (!chat && !path.endsWith("/responses")) {
      return answer(404, { error: { message: `No scripted route for ${path}` } });
    }
    const index = this.#next;
    this.#next += 1;
    const turn = this.#turns[index];
    if (turn !== undefined && "error" in turn) {
      return answer(
        503,
        { error: { message: "Recorded provider error", type: "server_error", code: "503" } },
        { "retry-after": "0", "retry-after-ms": "1" },
      );
    }
    const tools = turn === undefined ? [] : "unordered" in turn ? turn.unordered : turn;
    // Only the last recorded turn stands for a delivered reply; an earlier
    // empty one leaves the host to go on.
    const step: readonly ToolCall[] | string =
      tools.length > 0
        ? tools.map((name) => {
            const built: unknown = this.#arguments(name);
            if (!isObject(built)) throw new TypeError("The argument builder returns an object for each tool");
            return { name, arguments: built };
          })
        : turn !== undefined && index + 1 < this.#turns.length
          ? ""
          : "Done.";
    const offset = this.#calls;
    if (typeof step !== "string") this.#calls += step.length;
    return answer(
      200,
      chat
        ? chatDocument(step, this.#requests, offset, this.#model)
        : responsesDocument(step, this.#requests, offset, this.#model),
    );
  };
}

/** A Chat Completions answer; `offset` counts the tool calls the conversation already holds. */
function chatDocument(step: readonly ToolCall[] | string, number: number, offset: number, model: string): Json {
  const message =
    typeof step === "string"
      ? { role: "assistant", content: step }
      : {
          role: "assistant",
          content: null,
          tool_calls: step.map((call, n) => ({
            id: `call_${offset + 1 + n}`,
            type: "function",
            function: { name: call.name, arguments: JSON.stringify(call.arguments ?? {}) },
          })),
        };
  return {
    id: `chatcmpl-${number}`,
    object: "chat.completion",
    created: 0,
    model,
    choices: [{ index: 0, finish_reason: typeof step === "string" ? "stop" : "tool_calls", message }],
    usage: { prompt_tokens: 50, completion_tokens: 10, total_tokens: 60 },
  };
}

/** A Responses answer numbered `number`; `offset` counts the tool calls the conversation already holds. */
function responsesDocument(step: readonly ToolCall[] | string, number: number, offset: number, model: string): Json {
  const output: Json[] =
    typeof step === "string"
      ? [
          {
            type: "message",
            id: `msg_${number}`,
            role: "assistant",
            status: "completed",
            content: [{ type: "output_text", text: step, annotations: [] }],
          },
        ]
      : step.map((call, n) => ({
          type: "function_call",
          id: n === 0 ? `fc_${number}` : `fc_${number}_${n + 1}`,
          call_id: `call_${offset + 1 + n}`,
          name: call.name,
          arguments: JSON.stringify(call.arguments ?? {}),
          status: "completed",
        }));
  return {
    id: `resp_${number}`,
    object: "response",
    created_at: 0,
    status: "completed",
    model,
    output,
    parallel_tool_calls: output.length > 1,
    tool_choice: "auto",
    tools: [],
    usage: {
      input_tokens: 50,
      input_tokens_details: { cached_tokens: 0 },
      output_tokens: 10,
      output_tokens_details: { reasoning_tokens: 0 },
      total_tokens: 60,
    },
  };
}

function answer(status: number, document: Json, headers: Readonly<Record<string, string>> = {}): Response {
  return new Response(JSON.stringify(document), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}
