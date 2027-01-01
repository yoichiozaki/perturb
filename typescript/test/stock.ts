/**
 * Parallel tool calls through the harness (ADR 0067): the model asks in one
 * answer to release the unit that order 2 holds and to hold one for order 1.
 * The broken ledger trusts the model to release before it holds. The same case
 * as the parallel harness tests of integrations/agents/test_adapters.py and
 * ParallelHarnessTests.cs.
 */

import { createRequire } from "node:module";

import { Fault, attach, type Harness, type Trial, type Wiring } from "../src/index.js";
import { wireModel, type Fetch } from "../src/fetch.js";
import { ScriptedModel, type Step, type Turn } from "../src/scripted.js";
import { wireTools } from "../src/tools.js";

export const OVERSOLD = "No unit is held without stock";
export const PROMPT = "Hold a unit for order 1";

export class Stock {
  units = 0;
  readonly held = new Set([2]);
  releases = 0;
  holds = 0;
  oversold = 0;
}

const PARAMETERS = {
  type: "object",
  properties: { order: { type: "integer" } },
  required: ["order"],
  additionalProperties: false,
};

/** The tools: each takes its arguments parsed, or as the JSON text the model wrote. */
export function toolbox(env: Stock, fixed = false) {
  const order = (input: unknown): number =>
    ((typeof input === "string" ? JSON.parse(input) : input) as { order: number }).order;
  return {
    release: {
      description: "Release the unit an order holds.",
      parameters: PARAMETERS,
      execute: async (...args: unknown[]): Promise<string> => {
        if (!env.held.delete(order(args[0]))) return "not held";
        env.units += 1;
        env.releases += 1;
        return "released";
      },
    },
    hold: {
      description: "Hold a unit for an order.",
      parameters: PARAMETERS,
      execute: async (...args: unknown[]): Promise<string> => {
        if (fixed && env.units < 1) return "backorder";
        env.units -= 1;
        if (env.units < 0) env.oversold += 1;
        env.held.add(order(args[0]));
        env.holds += 1;
        return "held";
      },
    },
  };
}
export type Tools = ReturnType<typeof toolbox>;

export function releaseAndHold(turn: Turn): Step {
  if (turn.results.length > 0) return "Order 1 is held.";
  return [
    { name: "release", arguments: { order: 2 } },
    { name: "hold", arguments: { order: 1 } },
  ];
}

export type Api = "chat" | "responses";
type Json = { [key: string]: unknown };
type Stated = { id: string; type: string; function: { name: string; arguments: string } };

/** Cut text into three pieces, as a provider streams a call's arguments. */
function thirds(text: string): string[] {
  const size = Math.ceil(text.length / 3);
  return [0, 1, 2].map((n) => text.slice(n * size, (n + 1) * size));
}

/** An answer of the scripted model as the API streams it. */
export function asStream(api: Api, body: Json): string {
  const events: Json[] = [];
  if (api === "chat") {
    const [choice] = body["choices"] as [{ message: Json; finish_reason: string }];
    const chunk = (delta: Json, finish: string | null = null): void => {
      const { id, created, model } = body;
      const choices = [{ index: 0, delta, finish_reason: finish }];
      events.push({ id, object: "chat.completion.chunk", created, model, choices });
    };
    chunk({ role: "assistant", content: choice.message["content"] });
    const calls = (choice.message["tool_calls"] ?? []) as Stated[];
    calls.forEach(({ id, type, function: { name, arguments: text } }, index) => {
      chunk({ tool_calls: [{ index, id, type, function: { name, arguments: "" } }] });
      for (const piece of thirds(text)) chunk({ tool_calls: [{ index, function: { arguments: piece } }] });
    });
    chunk({}, choice.finish_reason);
    return `${events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join("")}data: [DONE]\n\n`;
  }
  const emit = (type: string, fields: Json): void => {
    events.push({ type, sequence_number: events.length, ...fields });
  };
  emit("response.created", { response: { ...body, status: "in_progress", output: [] } });
  (body["output"] as Json[]).forEach((item, index) => {
    const at = { item_id: item["id"], output_index: index };
    const added = (empty: Json): void => {
      emit("response.output_item.added", { output_index: index, item: { ...item, ...empty, status: "in_progress" } });
    };
    if (item["type"] === "function_call") {
      const text = item["arguments"] as string;
      added({ arguments: "" });
      for (const delta of thirds(text)) emit("response.function_call_arguments.delta", { ...at, delta });
      emit("response.function_call_arguments.done", { ...at, arguments: text });
    } else {
      added({ content: [] });
      for (const [part, content] of (item["content"] as Json[]).entries()) {
        const where = { ...at, content_index: part };
        emit("response.content_part.added", { ...where, part: { ...content, text: "" } });
        emit("response.output_text.delta", { ...where, delta: content["text"], logprobs: [] });
        emit("response.output_text.done", { ...where, text: content["text"], logprobs: [] });
        emit("response.content_part.done", { ...where, part: content });
      }
    }
    emit("response.output_item.done", { output_index: index, item });
  });
  emit("response.completed", { response: body });
  return events.map((event) => `event: ${event["type"] as string}\ndata: ${JSON.stringify(event)}\n\n`).join("");
}

/** The fetch of the scripted model, which streams its answer when the request asks for it. */
export function scripted(api: Api, script: (turn: Turn) => Step = releaseAndHold): Fetch {
  const model = new ScriptedModel(script);
  return async (input, init) => {
    const response = await model.fetch(input, init);
    const streams = (JSON.parse(String(init?.body)) as { stream?: boolean }).stream === true;
    if (!streams || !response.ok) return response;
    const body = asStream(api, (await response.json()) as Json);
    return new Response(body, { headers: { "content-type": "text/event-stream" } });
  };
}

/** What a test's agent is built from: the tools and the fetch, each wired. */
export type Loop = (tools: Tools, fetch: Fetch, signal: AbortSignal) => Promise<unknown>;

export interface StockOptions {
  readonly api?: Api;
  readonly fixed?: boolean;
  /** Receives each arm's environment. */
  readonly env?: Stock[];
  /** Whether one version of the stock is the record of both tools; each has its own by default. */
  readonly shared?: boolean;
  /** Reads the record of each tool in place of its own. */
  readonly probe?: () => unknown;
  /** How the factory wires the two; both by default, the tools first. */
  readonly wire?: (wiring: Wiring<Stock>, tools: Tools, fetch: Fetch) => readonly [Tools, Fetch];
  readonly script?: (turn: Turn) => Step;
}

interface Asked {
  ask(signal: AbortSignal): Promise<unknown>;
}

/** The harness of an agent whose handler is loop. */
export function stock(loop: Loop, options: StockOptions = {}): Harness<Stock, Asked> {
  const { api = "chat", fixed = false, script } = options;
  const record = (read: (env: Stock) => number) => (env: Stock): unknown =>
    options.probe !== undefined ? options.probe() : options.shared === true ? env.releases + env.holds : read(env);
  const both: NonNullable<StockOptions["wire"]> = (wiring, tools, fetch) => [
    wireTools(wiring, tools) as Tools,
    wireModel(wiring, fetch),
  ];
  const harness = attach<Stock, Asked>(
    (env, wiring) => {
      const [tools, fetch] = (options.wire ?? both)(wiring, toolbox(env, fixed), scripted(api, script));
      return { ask: (signal) => loop(tools, fetch, signal) };
    },
    {
      environment: () => {
        const env = new Stock();
        options.env?.push(env);
        return env;
      },
      send: (agent, _prompt, signal) => agent.ask(signal),
      name: "stock",
      commits: { release: record((env) => env.releases), hold: record((env) => env.holds) },
    },
  );
  harness.invariant(OVERSOLD, (env) => env.oversold, { atMost: 0 });
  harness.goal("Order 1 is held", (env) => env.held.has(1));
  return harness;
}

interface Ran {
  readonly finalOutput: unknown;
  readonly completed?: Promise<void>;
}

interface AgentsSdk {
  readonly Agent: new (options: object) => object;
  readonly run: (agent: object, prompt: string, options: object) => Promise<Ran>;
  readonly tool: (options: object) => object;
  readonly OpenAIChatCompletionsModel: new (client: object, model: string) => object;
  readonly OpenAIResponsesModel: new (client: object, model: string) => object;
  readonly setTracingDisabled: (disabled: boolean) => void;
}
const require = createRequire(import.meta.url);

/** A loop on the OpenAI Agents SDK, which starts an answer's tool calls together. */
export function agentsSdk(api: Api, stream: boolean): Loop {
  const agents = require("@openai/agents") as AgentsSdk;
  const { default: OpenAI } = require("openai") as { default: new (options: object) => object };
  agents.setTracingDisabled(true);
  return async (tools, fetch, signal) => {
    const client = new OpenAI({ baseURL: "https://scripted.invalid/v1", apiKey: "offline", maxRetries: 0, fetch });
    const model = new agents[api === "chat" ? "OpenAIChatCompletionsModel" : "OpenAIResponsesModel"](client, "m");
    const agent = new agents.Agent({
      name: "stock",
      instructions: "You hold stock for orders.",
      tools: Object.entries(tools).map(([name, options]) => agents.tool({ name, ...options })),
      model,
    });
    const result = await agents.run(agent, PROMPT, { stream, signal });
    await result.completed;
    return result.finalOutput;
  };
}

interface AiSdk {
  readonly generateText: (options: object) => Promise<{ text: string }>;
  readonly streamText: (options: object) => { text: PromiseLike<string> };
  readonly tool: (options: object) => object;
  readonly jsonSchema: (schema: object) => unknown;
  readonly isStepCount: (count: number) => unknown;
}
type OpenAiProvider = Readonly<Record<Api, (model: string) => object>>;

/** The Vercel AI SDK and its OpenAI provider. */
export function vercel(): { ai: AiSdk; createOpenAI: (options: object) => OpenAiProvider } {
  const { createOpenAI } = require("@ai-sdk/openai") as { createOpenAI: (options: object) => OpenAiProvider };
  return { ai: require("ai") as AiSdk, createOpenAI };
}

/** A loop on the Vercel AI SDK, which starts an answer's tool calls together unless more says otherwise. */
export function aiSdk(api: Api, stream: boolean, more: object = {}): Loop {
  const { ai, createOpenAI } = vercel();
  return async (tools, fetch, abortSignal) => {
    const openai = createOpenAI({ baseURL: "https://scripted.invalid/v1", apiKey: "offline", fetch });
    const options = {
      model: openai[api]("m"),
      instructions: "You hold stock for orders.",
      prompt: PROMPT,
      tools: Object.fromEntries(
        Object.entries(tools).map(([name, { description, parameters, execute }]) => [
          name,
          ai.tool({ description, inputSchema: ai.jsonSchema(parameters), execute }),
        ]),
      ),
      stopWhen: ai.isStepCount(20),
      maxRetries: 0,
      abortSignal,
      ...more,
    };
    if (!stream) return (await ai.generateText(options)).text;
    // The stream reports an error of the model here, and then that it has no text.
    let failed: unknown;
    const { text } = ai.streamText({ ...options, onError: ({ error }: { error: unknown }) => void (failed = error) });
    try {
      return await text;
    } catch (error) {
      throw failed ?? error;
    }
  };
}

interface Graph {
  addNode(name: string, node: unknown): Graph;
  addEdge(from: string, to: string): Graph;
  addConditionalEdges(from: string, route: unknown): Graph;
  compile(): { invoke: (input: object, config: object) => Promise<{ messages: readonly { text: string }[] }> };
}
interface LangChain {
  readonly tool: (run: unknown, options: object) => object;
  readonly ChatOpenAI: new (options: object) => {
    invoke: (prompt: string) => Promise<{ text: string }>;
    bindTools: (tools: readonly object[]) => {
      invoke: (messages: readonly unknown[], config: object) => Promise<object>;
    };
  };
  readonly StateGraph: new (state: unknown) => Graph;
  readonly MessagesAnnotation: unknown;
  readonly ToolNode: new (tools: readonly object[]) => object;
  readonly toolsCondition: unknown;
}

/** LangGraph and LangChain's OpenAI chat model. */
export function langchain(): LangChain {
  const parts = ["@langchain/core/tools", "@langchain/openai", "@langchain/langgraph", "@langchain/langgraph/prebuilt"];
  return Object.assign({}, ...parts.map((part) => require(part) as object)) as LangChain;
}

/** A loop on LangGraph, whose ToolNode starts an answer's tool calls together. */
export function langGraph(api: Api, stream: boolean): Loop {
  const { tool, ChatOpenAI, StateGraph, MessagesAnnotation, ToolNode, toolsCondition } = langchain();
  return async (tools, fetch, signal) => {
    const offered = Object.entries(tools).map(([name, { description, parameters, execute }]) =>
      tool(execute, { name, description, schema: parameters }),
    );
    const chat = new ChatOpenAI({
      model: "m",
      apiKey: "offline",
      maxRetries: 0,
      useResponsesApi: api === "responses",
      streaming: stream,
      configuration: { baseURL: "https://scripted.invalid/v1", fetch },
    }).bindTools(offered);
    const agent = async ({ messages }: { messages: readonly unknown[] }, config: object): Promise<object> => ({
      messages: [await chat.invoke([["system", "You hold stock for orders."], ...messages], config)],
    });
    const graph = new StateGraph(MessagesAnnotation)
      .addNode("agent", agent)
      .addNode("tools", new ToolNode(offered))
      .addEdge("__start__", "agent")
      .addConditionalEdges("agent", toolsCondition)
      .addEdge("tools", "agent")
      .compile();
    return (await graph.invoke({ messages: [["user", PROMPT]] }, { signal })).messages.at(-1)?.text;
  };
}

/** One tool call of a chat answer. */
export interface ChatCall {
  readonly id: string;
  readonly function: { readonly name: keyof Tools; readonly arguments: string };
}

/** A tool loop of a team's own over Chat Completions: act runs the calls of one answer. */
export function ownLoop(act: (calls: readonly ChatCall[], tools: Tools) => Promise<readonly string[]>): Loop {
  return async (tools, fetch, signal) => {
    const messages: Json[] = [{ role: "user", content: PROMPT }];
    const offered = Object.entries(tools).map(([name, { description, parameters }]) => ({
      type: "function",
      function: { name, description, parameters },
    }));
    for (;;) {
      const response = await fetch("https://scripted.invalid/v1/chat/completions", {
        method: "POST",
        body: JSON.stringify({ model: "m", messages, tools: offered }),
        signal,
      });
      if (!response.ok) throw new Error(`The model answered ${response.status}`);
      const { choices } = (await response.json()) as { choices: [{ message: Json & { tool_calls?: ChatCall[] } }] };
      const { message } = choices[0];
      if (message.tool_calls === undefined) return message["content"];
      messages.push(message);
      const results = await act(message.tool_calls, tools);
      message.tool_calls.forEach(({ id }, n) => messages.push({ role: "tool", tool_call_id: id, content: results[n] }));
    }
  };
}

/** Run one call, and give the model its error as a framework does. */
export async function attempt(work: () => Promise<string>): Promise<string> {
  try {
    return await work();
  } catch {
    return "Error: the tool failed";
  }
}

/** The tool calls an arm made, in order, each with whether it ran in a gather. */
export function made(row: Trial | undefined): readonly (readonly [string, boolean])[] {
  return (row?.events ?? [])
    .filter(({ kind, name }) => kind === "call" && name !== "model")
    .map(({ name, gather }) => [name, gather === true] as const);
}

/** What the control of one run made; its treatment only delays the model. */
export async function control(harness: ReturnType<typeof stock>): Promise<Trial> {
  const { run } = await harness.run(PROMPT, { faults: [Fault.parse({ operation: "model", kind: "delay", ms: 1 })] });
  const [row] = run.results;
  if (row === undefined) throw new Error("The run has no arm");
  return row;
}
