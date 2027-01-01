/**
 * The scripted model (ADR 0037, ADR 0084): the shared vectors of
 * conformance/scripted-model.json, which the Python and C# suites read too,
 * and the real OpenAI SDK and OpenAI Agents SDK answered by it.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { test } from "node:test";
import OpenAI from "openai";

import { INTERVENTIONS, faultFetch } from "../src/fetch.js";
import { Experiment, run } from "../src/index.js";
import { ScriptedModel, Turn, type ToolCall } from "../src/scripted.js";
import { ROOT } from "./support.js";

const require = createRequire(import.meta.url);
const agents = require("@openai/agents") as {
  Agent: new (options: object) => object;
  run: (agent: object, input: string) => Promise<{ finalOutput: unknown }>;
  tool: (options: object) => object;
  OpenAIChatCompletionsModel: new (client: OpenAI, model: string) => object;
  OpenAIResponsesModel: new (client: OpenAI, model: string) => object;
  setTracingDisabled: (disabled: boolean) => void;
};
agents.setTracingDisabled(true);

type Json = Record<string, unknown>;

interface Exchange {
  readonly path: string;
  readonly body: Json;
  readonly step?: { readonly call?: ToolCall[]; readonly answer?: string };
  readonly refused?: boolean;
  readonly status?: number;
  readonly turn?: { instructions: string; prompt: string; results: [string, string][]; tools: string[] };
  readonly answer?: Json;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance/scripted-model.json"), "utf8")) as {
  cases: { name: string; exchanges: Exchange[] }[];
};

/** The answer with each call's arguments parsed: the runtimes may space their JSON differently. */
function parsed(document: unknown): unknown {
  if (Array.isArray(document)) return document.map(parsed);
  if (typeof document !== "object" || document === null) return document;
  return Object.fromEntries(
    Object.entries(document).map(([key, value]) => [
      key,
      key === "arguments" && typeof value === "string" ? JSON.parse(value) : parsed(value),
    ]),
  );
}

const post = (model: ScriptedModel, path: string, body: unknown): Promise<Response> =>
  model.fetch(`https://scripted.invalid${path}`, { method: "POST", body: JSON.stringify(body) });

for (const vector of VECTORS.cases) {
  test(`the shared vector: ${vector.name}`, async () => {
    const steps = vector.exchanges.flatMap((exchange) => (exchange.step === undefined ? [] : [exchange.step]));
    const turns: Turn[] = [];
    const model = new ScriptedModel((turn) => {
      turns.push(turn);
      const step = steps[turns.length - 1];
      assert.ok(step !== undefined);
      return step.answer ?? (step.call as ToolCall[]);
    });
    for (const exchange of vector.exchanges) {
      const seen = turns.length;
      if (exchange.refused === true) {
        await assert.rejects(post(model, exchange.path, exchange.body), TypeError);
        continue;
      }
      const response = await post(model, exchange.path, exchange.body);
      assert.equal(response.status, exchange.status);
      assert.equal(response.headers.get("content-type"), "application/json");
      assert.deepEqual(parsed(await response.json()), parsed(exchange.answer));
      if (exchange.turn === undefined) {
        assert.equal(turns.length, seen);
        continue;
      }
      assert.equal(turns.length, seen + 1);
      const turn = turns[seen] as Turn;
      assert.deepEqual(
        { instructions: turn.instructions, prompt: turn.prompt, results: turn.results.map((r) => [...r]), tools: [...turn.tools] },
        exchange.turn,
      );
    }
    assert.equal(model.requests, vector.exchanges.length);
  });
}

test("a turn counts the calls it has seen and names the latest result", () => {
  const turn = new Turn("", "x", [["lookup", "a"], ["refund", "b"], ["lookup", "c"]], ["lookup"]);
  assert.equal(turn.called("lookup"), 2);
  assert.equal(turn.called("notify"), 0);
  assert.deepEqual(turn.last, ["lookup", "c"]);
  assert.equal(new Turn("", "", [], []).last, null);
  assert.ok(Object.isFrozen(turn) && Object.isFrozen(turn.results) && Object.isFrozen(turn.results[0]));
});

test("a step that is neither a call nor an answer is refused", async () => {
  for (const step of [undefined, null, 3, [], [{ name: "a" }, "b"], { name: 3 }, { name: "a", arguments: [1] }, {}]) {
    const model = new ScriptedModel(() => step as unknown as string);
    await assert.rejects(post(model, "/v1/chat/completions", { messages: [] }), TypeError);
    await assert.rejects(post(model, "/v1/responses", { input: "x" }), TypeError);
  }
  assert.throws(() => new ScriptedModel("answer" as never), TypeError);
  assert.throws(() => new ScriptedModel(() => "", { model: 3 as never }), TypeError);
});

test("a continuation of a response the model never gave is refused", async () => {
  const model = new ScriptedModel(() => "ok");
  await assert.rejects(post(model, "/v1/responses", { previous_response_id: "resp_9", input: "x" }), TypeError);
});

test("an aborted request is not answered", async () => {
  let asked = 0;
  const model = new ScriptedModel(() => {
    asked += 1;
    return "ok";
  });
  const controller = new AbortController();
  controller.abort(new Error("gone"));
  await assert.rejects(
    model.fetch("https://scripted.invalid/v1/chat/completions", {
      method: "POST",
      body: JSON.stringify({ messages: [] }),
      signal: controller.signal,
    }),
    /gone/,
  );
  assert.equal(asked, 0);
  assert.equal(model.requests, 0);
});

test("the answers name the model the options give", async () => {
  const model = new ScriptedModel(() => "ok", { model: "gpt-test" });
  const answer = (await (await post(model, "/v1/chat/completions", { messages: [] })).json()) as Json;
  assert.equal(answer["model"], "gpt-test");
});

test("a Request carries its body and URL to the model", async () => {
  const model = new ScriptedModel((turn) => `heard ${turn.prompt}`);
  const request = new Request("https://scripted.invalid/v1/chat/completions", {
    method: "POST",
    body: JSON.stringify({ messages: [{ role: "user", content: "hello" }] }),
  });
  const answer = (await (await model.fetch(request)).json()) as { choices: { message: { content: string } }[] };
  assert.equal(answer.choices[0]?.message.content, "heard hello");
});

function client(model: ScriptedModel): OpenAI {
  return new OpenAI({ baseURL: "https://scripted.invalid/v1", apiKey: "scripted", fetch: model.fetch });
}

const lookup = (turn: Turn): ToolCall | string =>
  turn.called("lookup") === 0 ? { name: "lookup", arguments: { order: "o-1" } } : `Order o-1 is ${turn.last?.[1]}.`;

test("the OpenAI SDK reads the scripted model's completions and responses", async () => {
  const model = new ScriptedModel(lookup);
  const openai = client(model);
  const tools = [{ type: "function" as const, function: { name: "lookup", parameters: { type: "object" } } }];
  const ask = { role: "user" as const, content: "Where is o-1?" };
  const first = await openai.chat.completions.create({ model: "m", messages: [ask], tools });
  const message = first.choices[0]?.message;
  const call = message?.tool_calls?.[0];
  assert.ok(message !== undefined && call !== undefined && call.type === "function");
  assert.deepEqual([call.function.name, JSON.parse(call.function.arguments)], ["lookup", { order: "o-1" }]);
  const second = await openai.chat.completions.create({
    model: "m",
    messages: [ask, message, { role: "tool", tool_call_id: call.id, content: "shipped" }],
    tools,
  });
  assert.equal(second.choices[0]?.message.content, "Order o-1 is shipped.");

  const functions = [{ type: "function" as const, name: "lookup", parameters: { type: "object" }, strict: false }];
  const started = await openai.responses.create({ model: "m", input: "Where is o-1?", tools: functions });
  const item = started.output[0];
  assert.ok(item !== undefined && item.type === "function_call");
  const ended = await openai.responses.create({
    model: "m",
    previous_response_id: started.id,
    input: [{ type: "function_call_output", call_id: item.call_id, output: JSON.stringify("delivered") }],
  });
  assert.equal(ended.output_text, "Order o-1 is delivered.");
  assert.equal(model.requests, 4);
});

for (const api of ["chat completions", "responses"] as const) {
  test(`an OpenAI Agents SDK agent runs its tool loop on the scripted model (${api})`, async () => {
    const model = new ScriptedModel(lookup);
    const orders: unknown[] = [];
    const agent = new agents.Agent({
      name: "clerk",
      instructions: "Answer in one sentence.",
      model:
        api === "responses"
          ? new agents.OpenAIResponsesModel(client(model), "m")
          : new agents.OpenAIChatCompletionsModel(client(model), "m"),
      tools: [
        agents.tool({
          name: "lookup",
          description: "Look up an order.",
          parameters: {
            type: "object",
            properties: { order: { type: "string" } },
            required: ["order"],
            additionalProperties: false,
          },
          strict: true,
          execute: async (input: { order: string }) => {
            orders.push(input.order);
            return "shipped";
          },
        }),
      ],
    });
    const result = await agents.run(agent, "Where is order o-1?");
    assert.equal(result.finalOutput, "Order o-1 is shipped.");
    assert.deepEqual(orders, ["o-1"]);
    assert.equal(model.requests, 2);
  });
}

test("a fault on the scripted model's traffic reaches the SDK as a real model's would", async () => {
  const reached: number[] = [];
  const experiment = Experiment.parse(
    {
      apiVersion: "perturb.dev/v1",
      name: "scripted",
      target: "scripted",
      hypothesis: "The client answers after one rate limit.",
      trials: 1,
      seed: 0,
      faults: [{ operation: "model", kind: "rate_limit", limit: 1 }],
      checks: [{ kind: "min", metric: "done", limit: 1 }],
    },
    { custom: new Set(Object.keys(INTERVENTIONS)) },
  );
  const result = await run(
    experiment,
    async (session) => {
      const model = new ScriptedModel(() => "ok");
      const openai = new OpenAI({
        baseURL: "https://scripted.invalid/v1",
        apiKey: "scripted",
        fetch: faultFetch(session, model.fetch),
      });
      const answer = await openai.chat.completions.create({ model: "m", messages: [{ role: "user", content: "x" }] });
      reached.push(model.requests);
      return { done: answer.choices[0]?.message.content === "ok" ? 1 : 0 };
    },
    { target: "scripted", operations: { model: "call" }, interventions: INTERVENTIONS },
  );
  assert.deepEqual(
    result.results.map((row) => row.outcome),
    ["Passed", "Passed"],
  );
  // The injected 429 never reached the model: the SDK's retry did.
  assert.deepEqual(reached, [1, 1]);
  assert.equal(result.results[1]?.events.filter((event) => event.kind === "inject").length, 1);
});
