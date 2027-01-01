import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";

import { Experiment, Fault, Injected, ValidationError, attach, run } from "../src/index.js";
import { wireModel, type Fetch } from "../src/fetch.js";
import { assertWiredTools, instrumentTools, wireTools } from "../src/tools.js";
import { attempt, control, made, ownLoop, releaseAndHold, stock, type ChatCall, type Tools } from "./stock.js";

const require = createRequire(import.meta.url);
const { tool: aiTool, jsonSchema } = require("ai") as {
  tool: (options: object) => { execute: (...args: unknown[]) => Promise<unknown> };
  jsonSchema: (schema: object) => unknown;
};
const sdk = require("@openai/agents") as {
  tool: (options: object) => { invoke: (context: object, input: string) => Promise<unknown> };
  RunContext: new () => object;
  Agent: new (options: object) => { asTool: (options: object) => object };
  run: (agent: object, prompt: string, options: object) => Promise<{ finalOutput: unknown }>;
  OpenAIResponsesModel: new (client: object, model: string) => object;
  OpenAIChatCompletionsModel: new (client: object, model: string) => object;
  setTracingDisabled: (disabled: boolean) => void;
  shellTool: (options: object) => { shell: { run: (action: object) => Promise<unknown> } };
  applyPatchTool: (options: object) => object;
  computerTool: (options: object) => object;
  hostedMcpTool: (options: object) => object;
  webSearchTool: () => object;
};
const { tool: agentTool, RunContext } = sdk;
const { createOpenAI } = require("@ai-sdk/openai") as {
  createOpenAI: (options: object) => {
    responses: (model: string) => object;
    tools: Record<"webSearch" | "applyPatch" | "shell" | "customTool", (options: object) => object>;
  };
};
const provider = createOpenAI({ apiKey: "offline" });
const { tool: langTool } = require("@langchain/core/tools") as {
  tool: (fn: () => Promise<string>, options: object) => { invoke: (args: object) => Promise<unknown> };
};
const experiment = Experiment.parse({
  apiVersion: "perturb.dev/v1",
  name: "tools",
  target: "tools",
  hypothesis: "The agent does not duplicate a write.",
  trials: 1,
  seed: 0,
  faults: [{ operation: "refund", kind: "response_loss" }],
  checks: [{ kind: "min", metric: "done", limit: 1 }, { kind: "max", metric: "writes", limit: 1 }],
});

function assertResponseLoss(error: unknown): void {
  assert.ok(error instanceof Injected && error.kind === "response_loss");
}

test("a lost acknowledgement is observed against the ledger", async () => {
  const ledgers: number[] = [];
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const original = { refund: Object.freeze({ description: "refund", execute: async () => ++ledger }) };
    const wired = instrumentTools(session, original, { commits: { refund: () => ledger } });
    assert.notEqual(wired.refund, original.refund);
    assert.equal(wired.refund.description, "refund");
    try {
      await wired.refund.execute();
    } catch (error) {
      assert.ok(error instanceof Injected);
    }
    ledgers.push(ledger);
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(ledgers, [1, 1]);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
});

test("an unregistered tool is refused and cannot change state", async () => {
  let ledger = 0;
  const result = await run(experiment, async (session) => {
    try {
      const tools = instrumentTools(session, { unwired: { execute: async () => ++ledger } });
      await tools.unwired.execute();
    } catch {
      // Frameworks may swallow a tool error.
    }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(ledger, 0);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Infrastructure Error"]);
});

test("async generator definitions are refused without starting their body", async () => {
  let started = false;
  const result = await run(experiment, async (session) => {
    try {
      instrumentTools(session, {
        refund: { async *execute() { started = true; yield "paid"; } },
      }, { commits: { refund: () => 0 } });
    } catch { /* consumed */ }
    return { done: 1, writes: Number(started) };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(started, false);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Infrastructure Error"]);
});

test("async iterable results are refused before the generator is iterated", async () => {
  let started = false;
  const result = await run(experiment, async (session) => {
    const tools = instrumentTools(session, {
      refund: {
        execute: async () => (async function* () { started = true; yield "paid"; })(),
      },
    }, { commits: { refund: () => 0 } });
    try { await tools.refund.execute(); } catch { /* consumed */ }
    return { done: 1, writes: Number(started) };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(started, false);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Infrastructure Error"]);
});

test("synchronous execution methods expose their asynchronous wrapper type", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "A sync method is wrapped with an honest async return type.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "refund", kind: "delay", ms: 1 }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  const result = await run(plan, async (session) => {
    const tools = instrumentTools(session, { refund: { execute: () => false } }, {
      commits: { refund: () => 0 },
    });
    const answer: Promise<boolean> = tools.refund.execute();
    assert.ok(answer instanceof Promise);
    assert.equal(await answer, false);
    return { done: 1 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
});

test("already instrumented definitions are refused on a later arm", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "A tool wrapper belongs to only one arm.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "refund", kind: "delay", ms: 1 }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  let shared: ReturnType<typeof instrumentTools<{ refund: { execute: () => Promise<number> } }>> | undefined;
  const result = await run(plan, async (session) => {
    if (shared === undefined) {
      shared = instrumentTools(session, { refund: { execute: async () => 1 } }, {
        commits: { refund: () => 0 },
      });
    } else {
      try {
        instrumentTools(session, shared, { commits: { refund: () => 0 } });
      } catch { /* consumed */ }
    }
    return { done: 1 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Infrastructure Error"]);
});

test("a registry containing a registered but unwired tool is refused before it runs", async () => {
  let effects = 0;
  const result = await run(experiment, async (session) => {
    const raw = { refund: { execute: async () => ++effects } };
    const wired = instrumentTools(session, raw, { commits: { refund: () => effects } });
    try {
      assertWiredTools(session, { ...wired, refund: raw.refund });
      await raw.refund.execute();
    } catch { /* the agent may swallow the refusal */ }
    return { done: 1, writes: effects };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(effects, 0);
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("registry validation accepts current wrappers and rejects replaced execution", async () => {
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const wired = instrumentTools(session, { refund: { execute: async () => ++ledger } }, {
      commits: { refund: () => ledger },
    });
    const checked = assertWiredTools(session, wired);
    assert.ok(Object.isFrozen(checked));
    try { await checked.refund.execute(); } catch (error) { assert.ok(error instanceof Injected); }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
  const tampered = await run(experiment, async (session) => {
    const wired = instrumentTools(session, { refund: { execute: async () => 1 } }, { commits: { refund: () => 0 } });
    wired.refund.execute = async () => 2;
    try { assertWiredTools(session, wired); } catch { /* consumed */ }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(tampered.results[0]?.outcome, "Infrastructure Error");
});

test("registry validation rejects a wrapper from a different arm or under another name", async () => {
  let saved: { execute: () => Promise<number> } | undefined;
  const result = await run(experiment, async (session) => {
    const wired = instrumentTools(session, { refund: { execute: async () => 1 } }, { commits: { refund: () => 0 } });
    if (saved === undefined) {
      saved = wired.refund;
      try { assertWiredTools(session, { other: wired.refund }); } catch { /* consumed */ }
    } else {
      try { assertWiredTools(session, { refund: saved }); } catch { /* consumed */ }
    }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Infrastructure Error"]);
  const again = await run(experiment, async (session) => {
    try { assertWiredTools(session, { refund: saved! }); } catch { /* consumed */ }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(again.results[0]?.outcome, "Infrastructure Error");
});

test("real SDK definitions retain their invocation path without a network", async () => {
  for (const sdk of ["ai", "langchain"] as const) {
    const outputs: unknown[] = [];
    const result = await run(experiment, async (session) => {
      let ledger = 0;
      const schema = { type: "object" as const, properties: {}, additionalProperties: false };
      if (sdk === "ai") {
        const ai = aiTool({ inputSchema: jsonSchema(schema), execute: async () => ++ledger });
        const wired = instrumentTools(session, { refund: ai }, { commits: { refund: () => ledger } });
        try {
          outputs.push(await wired.refund.execute({}, { toolCallId: "one", messages: [] }));
        } catch (error) {
          assertResponseLoss(error);
        }
      } else {
        const lang = langTool(async () => String(++ledger), { name: "refund", description: "refund", schema });
        const wired = instrumentTools(session, { refund: lang }, { commits: { refund: () => ledger } });
        try {
          outputs.push(await wired.refund.invoke({}));
        } catch (error) {
          assertResponseLoss(error);
        }
      }
      assert.equal(ledger, 1);
      return { done: 1, writes: ledger };
    }, { target: "tools", operations: { refund: "write" } });
    assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
    assert.deepEqual(outputs, sdk === "ai" ? [1] : ["1"]);
    assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
    assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
  }
});

test("an SDK tool whose execution cannot be intercepted is refused", async () => {
  let ledger = 0;
  const result = await run(experiment, async (session) => {
    const definition = agentTool({
      name: "refund",
      description: "refund",
      parameters: { type: "object", properties: {}, additionalProperties: false, required: [] },
      execute: async () => ++ledger,
    });
    try {
      instrumentTools(session, { refund: definition }, { commits: { refund: () => ledger } });
    } catch {
      // The SDK may consume an error, but the arm must still be a non-pass.
    }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(ledger, 0);
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("OpenAI Agents executes instrumented options constructed before its tool", async () => {
  const outputs: unknown[] = [];
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const options = {
      name: "refund",
      description: "refund",
      parameters: { type: "object", properties: {}, additionalProperties: false, required: [] },
      execute: async () => {
        ledger++;
        return { ok: true };
      },
    };
    const wired = instrumentTools(session, { refund: options }, { commits: { refund: () => ledger } });
    const tool = agentTool(wired.refund);
    outputs.push(await tool.invoke(new RunContext(), "{}"));
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.deepEqual(outputs, [{ ok: true }, "An error occurred while running the tool."]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
});

test("a framework's tool built from a spread of a wired definition runs its wired method", async () => {
  const outputs: unknown[] = [];
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const options = {
      description: "refund",
      parameters: { type: "object", properties: {}, additionalProperties: false, required: [] },
      execute: async () => String(++ledger),
    };
    const wired = instrumentTools(session, { refund: options }, { commits: { refund: () => ledger } });
    const tool = agentTool({ name: "refund", ...wired.refund });
    outputs.push(await tool.invoke(new RunContext(), "{}"));
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.deepEqual(outputs, ["1", "An error occurred while running the tool."]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
});

test("a spread of a wired definition is refused rather than recorded twice", async () => {
  const refusals: unknown[] = [];
  const result = await run(experiment, async (session) => {
    const commits = { refund: () => 0 };
    const wired = instrumentTools(session, { refund: { execute: async () => 1 } }, { commits });
    try {
      instrumentTools(session, { refund: { ...wired.refund } }, { commits });
    } catch (error) {
      refusals.push((error as { cause?: Error }).cause?.message ?? String(error));
    }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(refusals.length, 1);
  assert.match(String(refusals[0]), /Tool 'refund' is already instrumented/);
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("a read replacement receives the arguments and skips the real read", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "Reads may be stale.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "status", kind: "replace", value: "stale" }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  const seen: unknown[] = [];
  let reads = 0;
  const result = await run(plan, async (session) => {
    const tools = instrumentTools(session, {
      status: { execute: async (_args: { id: string }) => { reads++; return "fresh"; } },
    }, { fixtures: { status: (value, args) => ({ value, args }) } });
    seen.push(await tools.status.execute({ id: "order" }));
    return { done: 1 };
  }, { target: "tools", operations: { status: "read" } });
  assert.deepEqual(seen, ["fresh", { value: "stale", args: { id: "order" } }]);
  assert.equal(reads, 1);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
});

test("fixtures include non-enumerable own string keys", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "A stale fixture is not silently dropped.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "status", kind: "replace", value: "stale" }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  const seen: unknown[] = [];
  const result = await run(plan, async (session) => {
    const fixtures = {};
    Object.defineProperty(fixtures, "status", {
      value: (value: string, args: unknown) => ({ value, args }),
    });
    const tools = instrumentTools(session, {
      status: { execute: async (_args: object) => "fresh" },
    }, { fixtures });
    seen.push(await tools.status.execute({ id: "order" }));
    return { done: 1 };
  }, { target: "tools", operations: { status: "read" } });
  assert.deepEqual(seen, ["fresh", { value: "stale", args: { id: "order" } }]);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
});

test("commits and fixtures reject Map containers", async () => {
  for (const container of ["commits", "fixtures"] as const) {
    const plan = Experiment.parse({
      apiVersion: "perturb.dev/v1",
      name: "tools",
      target: "tools",
      hypothesis: "Tool options are plain records.",
      trials: 1,
      seed: 0,
      faults: [{ operation: container === "commits" ? "refund" : "status", kind: "delay", ms: 1 }],
      checks: [{ kind: "min", metric: "done", limit: 1 }],
    });
    let errorName: string | undefined;
    const result = await run(plan, async (session) => {
      try {
        if (container === "commits") {
          instrumentTools(session, { refund: { execute: async () => 1 } }, {
            commits: new Map([["refund", () => 0]]) as unknown as Record<string, () => unknown>,
          });
        } else {
          instrumentTools(session, { status: { execute: async () => "fresh" } }, {
            fixtures: new Map([["status", () => "stale"]]) as unknown as Record<string, (label: string) => unknown>,
          });
        }
      } catch (error) {
        errorName = error instanceof Error ? error.name : undefined;
      }
      return { done: 1 };
    }, {
      target: "tools",
      operations: container === "commits" ? { refund: "write" } : { status: "read" },
    });
    assert.equal(errorName, "TypeError");
    assert.equal(result.results[0]?.outcome, "Infrastructure Error");
  }
});

test("explicit null option containers are refused", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "Provided option containers are plain objects.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "refund", kind: "delay", ms: 1 }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  let errorMessage: string | undefined;
  const result = await run(plan, async (session) => {
    try {
      instrumentTools(session, { refund: { execute: async () => 1 } }, {
        commits: null as unknown as Record<string, () => unknown>,
      });
    } catch (error) {
      errorMessage = error instanceof Error ? error.message : undefined;
    }
    return { done: 1 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(errorMessage, "Tool commits must be a plain object");
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("accessor option entries are refused without invoking the getter", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "Option entries are values rather than getters.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "status", kind: "delay", ms: 1 }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  let getterCalls = 0;
  let errorMessage: string | undefined;
  const result = await run(plan, async (session) => {
    const fixtures = Object.defineProperty({}, "status", {
      get() { getterCalls++; return () => "stale"; },
    });
    try {
      instrumentTools(session, { status: { execute: async () => "fresh" } }, { fixtures });
    } catch (error) {
      errorMessage = error instanceof Error ? error.message : undefined;
    }
    return { done: 1 };
  }, { target: "tools", operations: { status: "read" } });
  assert.equal(getterCalls, 0);
  assert.equal(errorMessage, "Tool fixtures entries must be values");
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("symbol option keys are refused", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "Option keys are names.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "status", kind: "delay", ms: 1 }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  let errorMessage: string | undefined;
  const result = await run(plan, async (session) => {
    const fixtures = { [Symbol("status")]: () => "stale" };
    try {
      instrumentTools(session, { status: { execute: async () => "fresh" } }, {
        fixtures: fixtures as unknown as Record<string, (label: string) => unknown>,
      });
    } catch (error) {
      errorMessage = error instanceof Error ? error.message : undefined;
    }
    return { done: 1 };
  }, { target: "tools", operations: { status: "read" } });
  assert.equal(errorMessage, "Tool fixtures keys must be strings");
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("class tools retain their private-field receiver", async () => {
  class PrivateLedger {
    #state: { value: number };

    constructor(state: { value: number }) {
      this.#state = state;
    }

    async execute(): Promise<number> {
      this.#state.value++;
      return this.#state.value;
    }
  }
  const values: number[] = [];
  const result = await run(experiment, async (session) => {
    const state = { value: 0 };
    const tools = instrumentTools(session, { refund: new PrivateLedger(state) }, {
      commits: { refund: () => state.value },
    });
    try { await tools.refund.execute(); } catch (error) { assert.ok(error instanceof Injected); }
    values.push(state.value);
    return { done: 1, writes: state.value };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(values, [1, 1]);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
});

test("call tools use the session and fail before executing", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "Calls can fail before execution.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "notify", kind: "fail" }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  const effects: number[] = [];
  const result = await run(plan, async (session) => {
    let called = 0;
    const tools = instrumentTools(session, { notify: { execute: async () => ++called } });
    try { await tools.notify.execute(); } catch (error) { assert.ok(error instanceof Injected); }
    effects.push(called);
    return { done: 1 };
  }, { target: "tools", operations: { notify: "call" } });
  assert.deepEqual(effects, [1, 0]);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
});

test("call tool request cancellation reaches the engine dispatch", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "A request abort cancels the dispatched tool call.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "notify", kind: "delay", ms: 50 }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  const effects: number[] = [];
  const cancelled: boolean[] = [];
  const result = await run(plan, async (session) => {
    let called = 0;
    const tools = instrumentTools(session, {
      notify: {
        execute: async (_args: object, _options: { abortSignal: AbortSignal }) => ++called,
      },
    });
    const controller = new AbortController();
    const pending = tools.notify.execute({}, { abortSignal: controller.signal });
    controller.abort();
    try {
      await pending;
      cancelled.push(false);
    } catch (error) {
      cancelled.push(error instanceof Error && error.name === "AbortError");
    }
    effects.push(called);
    return { done: 1 };
  }, { target: "tools", operations: { notify: "call" } });
  assert.deepEqual(effects, [0, 0]);
  assert.deepEqual(cancelled, [true, true]);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
});

test("probe failures cannot be hidden", async () => {
  let effects = 0;
  const result = await run(experiment, async (session) => {
    const tools = instrumentTools(session, { refund: { execute: async () => ++effects } }, {
      commits: { refund: () => { throw new Error("private"); } },
    });
    try { await tools.refund.execute(); } catch { /* consumed by the agent */ }
    return { done: 1, writes: effects };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(effects, 0);
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("retrying a committed write fails the same ledger check", async () => {
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const tools = instrumentTools(session, { refund: { execute: async () => ++ledger } }, {
      commits: { refund: () => ledger },
    });
    try { await tools.refund.execute(); } catch (error) {
      assert.ok(error instanceof Injected);
      await tools.refund.execute();
    }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Failed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
  assert.equal(result.results[1]?.metrics.get("writes"), 2);
});

test("a missing commit probe is refused before a tool is called", async () => {
  const result = await run(experiment, async (session) => {
    try { instrumentTools(session, { refund: { execute: async () => 1 } }); } catch { /* consumed */ }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("non-enumerable definitions are wired rather than silently omitted", async () => {
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const definitions = { refund: { execute: async () => ++ledger } };
    Object.defineProperty(definitions, "refund", { enumerable: false });
    const tools = instrumentTools(session, definitions, { commits: { refund: () => ledger } });
    assert.equal(Object.keys(tools).length, 0);
    try { await tools.refund.execute(); } catch (error) { assert.ok(error instanceof Injected); }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
});

test("a symbol-named definition is refused instead of being omitted", async () => {
  const result = await run(experiment, async (session) => {
    try {
      instrumentTools(session, { [Symbol("hidden")]: { execute: async () => 1 } });
    } catch { /* consumed */ }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("failing or asynchronous fixtures are infrastructure errors even when swallowed", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "tools",
    target: "tools",
    hypothesis: "Reads may be stale.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "status", kind: "replace", value: "stale" }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  for (const fixture of [
    () => { throw new Error("private"); },
    async () => { throw new Error("private"); },
  ]) {
    const result = await run(plan, async (session) => {
      const tools = instrumentTools(session, { status: { execute: async () => "fresh" } }, {
        fixtures: { status: fixture },
      });
      try { await tools.status.execute(); } catch { /* consumed */ }
      return { done: 1 };
    }, { target: "tools", operations: { status: "read" } });
    assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Infrastructure Error"]);
  }
});

test("an already cancelled execution is neither run nor injected", async () => {
  let ledger = 0;
  const result = await run(experiment, async (session) => {
    const tools = instrumentTools(session, {
      refund: { execute: async (_args: object, _options: { abortSignal: AbortSignal }) => ++ledger },
    }, { commits: { refund: () => ledger } });
    const controller = new AbortController();
    controller.abort();
    await assert.rejects(tools.refund.execute({}, { abortSignal: controller.signal }), { name: "AbortError" });
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(ledger, 0);
  assert.equal(result.results[0]?.outcome, "Passed");
  assert.ok(result.results.every((row) => row.events.every((event) => event.kind !== "inject")));
});

test("an OpenAI-style details signal is respected before execution", async () => {
  let ledger = 0;
  const result = await run(experiment, async (session) => {
    const tools = instrumentTools(session, {
      refund: { execute: async (_args: object, _context: object, _details: { signal: AbortSignal }) => ++ledger },
    }, { commits: { refund: () => ledger } });
    const controller = new AbortController();
    controller.abort();
    await assert.rejects(tools.refund.execute({}, {}, { signal: controller.signal }), { name: "AbortError" });
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(ledger, 0);
  assert.equal(result.results[0]?.outcome, "Passed");
  assert.ok(result.results.every((row) => row.events.every((event) => event.kind !== "inject")));
});

test("a non-Error thrown after a write cannot produce a pass", async () => {
  let ledger = 0;
  const result = await run(experiment, async (session) => {
    const tools = instrumentTools(session, { refund: { execute: async () => { ledger++; throw "failed"; } } }, {
      commits: { refund: () => ledger },
    });
    try { await tools.refund.execute(); } catch { /* consumed */ }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(ledger, 1);
  assert.equal(result.results[0]?.outcome, "Infrastructure Error");
});

test("an AbortError without an aborted signal still probes a failed write", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v3",
    sampling: "scripted",
    name: "tools",
    target: "tools",
    hypothesis: "Failed writes may have committed.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "refund", kind: "response_loss" }],
    checks: [{ kind: "min", metric: "done", limit: 1 }],
  });
  const result = await run(plan, async (session) => {
    let ledger = 0;
    const tools = instrumentTools(session, {
      refund: { execute: async () => { ledger++; throw new DOMException("failed", "AbortError"); } },
    }, { commits: { refund: () => ledger } });
    try { await tools.refund.execute(); } catch { /* consumed */ }
    return { done: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results.every((row) => row.events.some((event) => event.kind === "commit")));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
});

test("a held write receives the arm signal after its request signal expires", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v3",
    sampling: "scripted",
    name: "tools",
    target: "tools",
    hypothesis: "A timed-out write still completes under the arm lifetime.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "refund", kind: "late", calls: 2 }],
    checks: [{ kind: "min", metric: "writes", limit: 1 }],
  });
  const writes: number[] = [];
  const result = await run(plan, async (session) => {
    let ledger = 0;
    const controller = new AbortController();
    const tools = instrumentTools(session, {
      refund: {
        execute: async (_args: object, options: { abortSignal: AbortSignal }) => {
          options.abortSignal.throwIfAborted();
          return ++ledger;
        },
      },
    }, { commits: { refund: () => ledger } });
    try {
      await tools.refund.execute({}, { abortSignal: controller.signal });
    } catch (error) {
      assert.ok(error instanceof Injected);
      controller.abort();
    }
    await session.settle();
    writes.push(ledger);
    return { writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(writes, [1, 1]);
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "complete"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
});

test("a cancelled request cannot start a write after its async probe resolves", async () => {
  let ledger = 0;
  const result = await run(experiment, async (session) => {
    let releaseProbe!: () => void;
    let probeStarted!: () => void;
    const probeGate = new Promise<void>((resolve) => { releaseProbe = resolve; });
    const started = new Promise<void>((resolve) => { probeStarted = resolve; });
    const tools = instrumentTools(session, {
      refund: { execute: async (_args: object, _options: { abortSignal: AbortSignal }) => ++ledger },
    }, {
      commits: {
        refund: async () => {
          probeStarted();
          await probeGate;
          return ledger;
        },
      },
    });
    const controller = new AbortController();
    const pending = tools.refund.execute({}, { abortSignal: controller.signal });
    await started;
    controller.abort();
    releaseProbe();
    try { await pending; } catch { /* cancelled request */ }
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.equal(ledger, 0);
  assert.ok(result.results.every((row) => row.outcome !== "Infrastructure Error"));
});

test("a late write is observed when the host settles", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v3",
    sampling: "scripted",
    name: "tools",
    target: "tools",
    hypothesis: "A delayed write is measured after it completes.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "refund", kind: "late", calls: 2 }],
    checks: [{ kind: "min", metric: "writes", limit: 1 }],
  });
  const result = await run(plan, async (session) => {
    let ledger = 0;
    const tools = instrumentTools(session, { refund: { execute: async () => ++ledger } }, {
      commits: { refund: () => ledger },
    });
    try { await tools.refund.execute(); } catch (error) { assert.ok(error instanceof Injected); }
    await session.settle();
    return { writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "complete"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject" && event.exposure === "applied"));
});

/** A ledger that each arm of a harness starts empty. */
class Ledger {
  readonly refunds: string[] = [];
}

test("wireTools offers each definition and wires it through the arm", async () => {
  const seen: unknown[] = [];
  const discovered: boolean[] = [];
  const harness = attach(
    (env: Ledger, wiring) => {
      const definitions = {
        status: { description: "Read a refund.", execute: async (_input: { order: string }) => env.refunds.length },
        refund: {
          description: 7,
          execute: async ({ order }: { order: string }) => {
            env.refunds.push(order);
            return "refunded";
          },
        },
      };
      const tools = wireTools(wiring, definitions, { agent: "billing" });
      if (wiring.discovering) discovered.push(tools.status === (definitions.status as unknown));
      return { ask: async () => seen.push(await tools.refund.execute({ order: "o-1" }), await tools.status.execute({ order: "o-1" })) };
    },
    {
      environment: () => new Ledger(),
      send: (agent) => agent.ask(),
      name: "desk",
      commits: { refund: (env) => env.refunds.length },
      stale: { status: (env, input) => `${env.refunds.length} for ${(input as { order: string }).order}, but stale` },
    },
  );
  harness.goal("The order is refunded", (env) => env.refunds.length === 1);
  const found = await harness.capabilities();
  // While the harness discovers the agent, the tools are the definitions themselves.
  assert.deepEqual(discovered, [true]);
  assert.deepEqual(
    found.tools.map(({ tool, capability }) => [tool.name, tool.description, tool.agent, capability]),
    [
      ["status", "Read a refund.", "billing", "read"],
      ["refund", undefined, "billing", "write"],
    ],
  );
  const result = await harness.run("o-1", {
    faults: [Fault.parse({ operation: "status", kind: "replace", value: "stale" })],
  });
  result.assertPassed();
  assert.deepEqual(seen, ["refunded", 1, "refunded", "1 for o-1, but stale"]);
  for (const row of result.run.results) {
    const calls = row.events.filter((e) => e.kind === "call");
    assert.deepEqual(calls.map((e) => [e.name, e.agent]), [["refund", "billing"], ["status", "billing"]]);
    assert.equal(row.events.filter((e) => e.kind === "commit").length, 1);
  }
});

test("wireTools refuses while it discovers what no arm could wire", async () => {
  const constructed = agentTool({
    name: "refund",
    description: "Refund an order",
    parameters: { type: "object", properties: {}, required: [], additionalProperties: false },
    strict: true,
    execute: async () => "refunded",
  });
  const desk = new sdk.Agent({ name: "desk", instructions: "" }).asTool({ toolName: "desk", toolDescription: "" });
  const container = sdk.shellTool({ environment: { type: "container_reference", containerId: "c-1" } });
  const { shell } = sdk.shellTool({ shell: { run: async () => ({ output: [] }) } });
  const execute = async (): Promise<string> => "refunded";
  const built =
    "is already built by the OpenAI Agents SDK, which hides its function and the errors it raises; pass its options " +
    "to wireTools and build it from the result, as tool({ name, ...options }), or state it with wiring.offer";
  const hosted =
    "runs at the model's provider, within the model's answer; give it to the agent as it is, not to wireTools";
  const actions =
    "runs several actions in one call and shows the model no error, so no fault can act on it; " +
    "state it with wiring.offer";
  const none = "needs an execute or _call function; state a tool that has none with wiring.offer";
  const server = { serverLabel: "s", serverUrl: "https://offline.invalid/mcp" };
  for (const [definitions, error, message] of [
    [{ refund: constructed }, TypeError, built],
    [{ desk }, TypeError, built],
    [{ web_search: sdk.webSearchTool() }, TypeError, hosted],
    [{ hosted_mcp: sdk.hostedMcpTool(server) }, TypeError, hosted],
    [{ shell: container }, TypeError, hosted],
    [{ computer: sdk.computerTool({ name: "computer", computer: {} }) }, TypeError, actions],
    [{ web_search: provider.tools.webSearch({}) }, TypeError, hosted],
    [
      { patch: provider.tools.applyPatch({ execute }) },
      ValidationError,
      "is 'apply_patch' to its framework; key it by the name the model calls",
    ],
    [{ refund: { description: "Refund" } }, TypeError, none],
    [{ refund: { type: "function", function: { name: "refund" } } }, TypeError, none],
    [
      { terminal: { type: "shell", name: "terminal", shell } },
      ValidationError,
      "is 'shell' to its framework; key it by the name the model calls",
    ],
    [{ refund: { async *execute() { yield "refunded"; } } }, TypeError, /Tool 'refund' must not stream/],
    [{ refund: { name: "issue_refund", execute } }, ValidationError, /'refund' is 'issue_refund' to its framework; key it/],
    [[{ name: "refund", execute }], TypeError, /Pass a map of tool definitions/],
    [{ [Symbol("refund")]: { execute } }, ValidationError, /'Symbol\(refund\)' is not a valid operation name/],
  ] as const) {
    const harness = attach((_env: Ledger, wiring) => wireTools(wiring, definitions as unknown as Record<string, object>), {
      environment: () => new Ledger(),
      send: () => undefined,
    });
    const [name = ""] = Object.keys(definitions);
    const said = (text: string): boolean =>
      typeof message === "string" ? text === `Tool '${name}' ${message}` : message.test(text);
    await assert.rejects(harness.capabilities(), (raised: Error) => raised instanceof error && said(raised.message));
  }
});

test("an instrumented tool keeps the name of its function, by which an SDK may name it", async () => {
  // Checked after the run: the engine records what a scenario throws as the arm's outcome.
  const names: string[] = [];
  await run(experiment, async (session) => {
    const named = { refund: { execute: async function refund_order() { return "refunded"; } } };
    const tools = instrumentTools(session, named, { commits: { refund: () => 0 } });
    const built = agentTool({
      description: "Refund an order",
      parameters: { type: "object", properties: {}, required: [], additionalProperties: false },
      strict: true,
      execute: tools.refund.execute,
    }) as unknown as { name: string };
    names.push(tools.refund.execute.name, built.name);
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(names, Array(4).fill("refund_order"));
});

// Each framework passes the id of the model's call in a place of its own. The
// input has a member the model did not write, as a schema's default adds one, so
// only the id can place the call.
const given = (call: ChatCall): object => ({ ...(JSON.parse(call.function.arguments) as object), note: "" });
const anything = { type: "object", properties: {}, required: [], additionalProperties: true };
for (const [framework, start, wire] of [
  [
    "the AI SDK",
    (tools: Tools, call: ChatCall) =>
      aiTool({ inputSchema: jsonSchema(anything), ...tools[call.function.name] }).execute(given(call), {
        toolCallId: call.id,
        messages: [],
      }),
    undefined,
  ],
  [
    "the OpenAI Agents SDK",
    (tools: Tools, call: ChatCall) => {
      const { name } = call.function;
      const built = agentTool({ name, ...tools[name], parameters: anything, strict: false }) as unknown as {
        invoke: (context: object, input: string, details: object) => Promise<unknown>;
      };
      return built.invoke(new RunContext(), JSON.stringify(given(call)), { toolCall: { callId: call.id } });
    },
    undefined,
  ],
  [
    "LangChain",
    (tools: Tools, call: ChatCall) => {
      const { name } = call.function;
      return (tools[name] as unknown as { invoke: (input: object) => Promise<unknown> }).invoke({
        type: "tool_call",
        id: call.id,
        name,
        args: given(call),
      });
    },
    (tools: Tools) =>
      Object.fromEntries(
        Object.entries(tools).map(([name, { description, execute }]) => [
          name,
          langTool(execute as () => Promise<string>, { name, description, schema: anything }),
        ]),
      ) as unknown as Tools,
  ],
] as const) {
  test(`${framework} passes the id that places a call among those of its answer`, async () => {
    const loop = ownLoop(async (calls, tools) => {
      const results = await Promise.all(calls.map((call) => start(tools, call)));
      return results.map((result) => JSON.stringify(result));
    });
    const row = await control(
      stock(loop, {
        wire: (wiring, tools, fetch) => [
          wireTools(wiring, wire === undefined ? tools : wire(tools)) as Tools,
          wireModel(wiring, fetch),
        ],
      }),
    );
    assert.deepEqual(made(row), [["release", true], ["hold", true]]);
    assert.equal(row.outcome, "Passed");
  });
}

test("a call that its own signal ends while it waits leaves the others their places", async () => {
  // The answer asks for three calls and the third never comes, so the first two wait for it.
  const loop = ownLoop(async (calls, tools) => {
    const request = new AbortController();
    const begin = ({ id, function: { name, arguments: text } }: ChatCall, options: object): Promise<string> =>
      attempt(() => tools[name].execute(JSON.parse(text), { toolCallId: id, ...options }));
    const [first, second] = calls as [ChatCall, ChatCall, ChatCall];
    const started = [begin(first, { abortSignal: request.signal }), begin(second, {})];
    request.abort();
    return [...(await Promise.all(started)), "not run"];
  });
  const row = await control(
    stock(loop, {
      script: (turn) =>
        turn.results.length > 0
          ? "Order 1 is held."
          : [
              { name: "release", arguments: { order: 2 } },
              { name: "hold", arguments: { order: 1 } },
              { name: "hold", arguments: { order: 3 } },
            ],
    }),
  );
  // The hold is alone in its batch, so it runs as an ordinary call.
  assert.deepEqual(made(row), [["hold", false]]);
});

/** The files of one arm, behind the Agents SDK's shell and editor. Only an instance reaches its private state. */
class Disk {
  readonly #files = new Map<string, string>();
  version = 0;
  get files(): readonly string[] {
    return [...this.#files.keys()].sort();
  }
  private put(path: string, text: string | null): void {
    if (text === null) this.#files.delete(path);
    else this.#files.set(path, text);
    this.version += 1;
  }
  async run({ commands }: { commands: readonly string[] }): Promise<object> {
    const [command = ""] = commands;
    if (command === "false") throw new Error("the shell is broken");
    this.put(command.replace("touch ", ""), "");
    return { output: [{ stdout: "done", stderr: "", outcome: { type: "exit", exitCode: 0 } }] };
  }
  async createFile({ path, diff }: { path: string; diff: string }): Promise<void> {
    this.put(path, diff);
  }
  async updateFile({ path, diff }: { path: string; diff: string }): Promise<object> {
    this.put(path, diff);
    return { status: "completed", output: `updated ${path}` };
  }
  async deleteFile({ path }: { path: string }): Promise<void> {
    this.put(path, null);
  }
}

/** A model whose answers are the given output items, one list after another, and what each request told it. */
function answering(outputs: readonly (readonly object[])[], heard: Record<string, unknown>[][]): Fetch {
  let asked = 0;
  return async (_input, init) => {
    heard.push((JSON.parse(String(init?.body)) as { input: Record<string, unknown>[] }).input);
    const n = asked++;
    const content = [{ type: "output_text", text: "done", annotations: [] }];
    const done = { type: "message", id: `m-${n}`, role: "assistant", status: "completed", content };
    const output = outputs[n] ?? [done];
    const answer = { id: `r-${n}`, object: "response", created_at: 0, status: "completed", model: "m", output };
    return new Response(JSON.stringify({ ...answer, usage: null, parallel_tool_calls: true, tools: [] }), {
      headers: { "content-type": "application/json" },
    });
  };
}

const item = (type: string, n: number, body: object): object => {
  return { type, id: `i-${n}`, call_id: `c-${n}`, status: "completed", ...body };
};
const runs = (n: number, command: string): object => {
  const action = { commands: [command], timeout_ms: null, max_output_length: null };
  return item("shell_call", n, { action, environment: null });
};
const edits = (n: number, operation: object): object => item("apply_patch_call", n, { operation });

/** An agent of the Agents SDK that has only its built-in shell and editor, wired. */
function builtIns(outputs: readonly (readonly object[])[]) {
  const heard: Record<string, unknown>[][] = [];
  const disks: Disk[] = [];
  const { default: OpenAI } = require("openai") as { default: new (options: object) => object };
  sdk.setTracingDisabled(true);
  const harness = attach<Disk, object>(
    (env, wiring) => {
      const tools = { shell: sdk.shellTool({ shell: env }), apply_patch: sdk.applyPatchTool({ editor: env }) };
      const fetch = wireModel(wiring, answering(outputs, heard));
      const client = new OpenAI({ baseURL: "https://offline.invalid/v1", apiKey: "offline", maxRetries: 0, fetch });
      const model = new sdk.OpenAIResponsesModel(client, "m");
      return new sdk.Agent({ name: "disk", instructions: "", tools: Object.values(wireTools(wiring, tools)), model });
    },
    {
      environment: () => {
        disks.push(new Disk());
        return disks.at(-1) as Disk;
      },
      send: (agent, prompt, signal) => sdk.run(agent, prompt, { signal }),
      name: "disk",
      commits: { shell: (env) => env.version, apply_patch: (env) => env.version },
    },
  );
  harness.goal("The request is answered", () => true);
  return { harness, heard, disks };
}

test("a local shell and an editor of the OpenAI Agents SDK are wired through their host's methods", async () => {
  const { harness, heard, disks } = builtIns([
    [runs(1, "touch a"), edits(2, { type: "create_file", path: "b", diff: "+1" })],
    [edits(3, { type: "update_file", path: "b", diff: "+2" })],
    [edits(4, { type: "delete_file", path: "b" })],
  ]);
  const offered = String(await harness.capabilities());
  for (const name of ["shell      ", "apply_patch"]) {
    assert.ok(offered.includes(`\n  ${name}  write  declared  commit probe\n`), offered);
  }
  const faults = [
    Fault.parse({ operation: "shell", kind: "response_loss" }),
    Fault.parse({ operation: "apply_patch", kind: "fail" }),
  ];
  const { results } = (await harness.run("go", { faults })).run;
  const [control, treated] = results;
  const calls = control?.events.filter((e) => e.kind === "call" && e.name !== "model").map((e) => e.name);
  assert.deepEqual(calls?.toSorted(), ["apply_patch", "apply_patch", "apply_patch", "shell"]);
  assert.equal(control?.events.filter((e) => e.kind === "commit").length, 4);
  assert.deepEqual(disks.slice(1).map((disk) => disk.files), [["a"], ["a"]]);
  assert.deepEqual(results.map((row) => row.outcome), ["Passed", "Passed"]);
  // The shell wrote and its reply was lost; the editor never created b. The SDK tells the model of both failures.
  const injected = treated?.events.filter((e) => e.kind === "inject").map((e) => e.name);
  assert.deepEqual(injected?.toSorted(), ["fail", "response_loss"]);
  const told = heard.slice(4)[1] ?? [];
  const shell = told.find(({ type }) => type === "shell_call_output") as { output: { stderr: string }[] };
  const patch = told.find(({ type }) => type === "apply_patch_call_output") as { status: string; output: string };
  assert.match(shell.output[0]?.stderr ?? "", /response_loss/);
  assert.equal(patch.status, "failed");
  assert.match(patch.output, /fail/);
});

test("a shell that fails on its own is a call that did not commit", async () => {
  const { harness, heard } = builtIns([[runs(1, "false")]]);
  const delayed = [Fault.parse({ operation: "shell", kind: "delay", ms: 1 })];
  const [control] = (await harness.run("go", { faults: delayed })).run.results;
  assert.deepEqual(control?.events.filter((e) => e.kind !== "mark").map((e) => [e.kind, e.name]), [
    ["call", "model"],
    ["call", "shell"],
    ["call", "model"],
  ]);
  const output = heard[1]?.find(({ type }) => type === "shell_call_output") as { output: { stderr: string }[] };
  assert.equal(output.output[0]?.stderr, "the shell is broken");
});

test("registry validation reads the methods of a built-in tool, and one is not wired twice", async () => {
  const wrote: boolean[] = [];
  const shells: unknown[] = [];
  const check = async (spoil: (wired: { shell: { shell: { run: unknown } } }) => void): Promise<string | undefined> => {
    const result = await run(experiment, async (session) => {
      const raw = { shell: sdk.shellTool({ shell: { run: async () => void wrote.push(true) } }) };
      const wired = instrumentTools(session, raw, { commits: { shell: () => wrote.length } });
      shells.push(wired.shell === raw.shell, wired.shell.shell === raw.shell.shell);
      spoil(wired as unknown as { shell: { shell: { run: unknown } } });
      try {
        assertWiredTools(session, wired);
      } catch { /* consumed */ }
      return { done: 1, writes: 0 };
    }, { target: "tools", operations: { shell: "write", refund: "write" } });
    return result.results[0]?.outcome;
  };
  assert.equal(await check(() => undefined), "Passed");
  assert.equal(await check((wired) => (wired.shell.shell.run = async () => undefined)), "Infrastructure Error");
  assert.equal(await check((wired) => (wired.shell.shell = { run: wired.shell.shell.run })), "Infrastructure Error");
  // The host's own tool is not changed.
  assert.deepEqual(new Set(shells), new Set([false]));
  const twice = await run(experiment, async (session) => {
    const commits = { shell: () => 0 };
    const raw = { shell: sdk.shellTool({ shell: { run: async () => undefined } }) };
    const wired = instrumentTools(session, raw, { commits });
    try {
      instrumentTools(session, { shell: { ...wired.shell } }, { commits });
    } catch { /* consumed */ }
    return { done: 1, writes: 0 };
  }, { target: "tools", operations: { shell: "write", refund: "write" } });
  assert.equal(twice.results[0]?.outcome, "Infrastructure Error");
});

const OUTSIDE = (name: string): string =>
  `error: The agent called the function of '${name}' that wireTools was given, which runs outside Perturb; ` +
  "build the agent on the tools that wireTools returned";
const turnByTurn = ownLoop(async (calls, tools) => {
  const results: string[] = [];
  for (const { function: { name, arguments: text } } of calls) {
    results.push(await attempt(() => tools[name].execute(JSON.parse(text))));
  }
  return results;
});
const once = [Fault.parse({ operation: "model", kind: "delay", ms: 1 })];

test("an agent that keeps the definitions it gave wireTools ends the arm before they run", async () => {
  const kept: Tools[] = [];
  const keep = stock(turnByTurn, {
    wire: (wiring, tools, fetch) => {
      wireTools(wiring, tools);
      if (!wiring.discovering) kept.push(tools);
      return [tools, wireModel(wiring, fetch)];
    },
  });
  const result = await keep.run("hello", { faults: once });
  assert.deepEqual(result.run.results.map((row) => row.outcome), ["Infrastructure Error"]);
  assert.ok(result.summary().includes(OUTSIDE("release")), result.summary());
  assert.deepEqual(made(result.run.results[0]), []);
  // After the arm the definitions are the host's again, and work.
  const [release] = kept.map((tools) => tools.release);
  assert.equal(await release?.execute({ order: 2 }), "released");
});

test("a tool of an SDK built on the definition itself is refused the same way, and one of a class", async () => {
  const classed = (tools: Tools): Tools =>
    Object.fromEntries(
      Object.entries(tools).map(([name, { description, execute }]) => [
        name,
        langTool(execute as () => Promise<string>, { name, description, schema: anything }),
      ]),
    ) as unknown as Tools;
  const built = (definition: object, input: object): Promise<unknown> => {
    const options = Object.assign(definition, { name: "release", parameters: anything, strict: false });
    return agentTool(options).invoke(new RunContext(), JSON.stringify(input));
  };
  const invoked = (tool: object, input: object): Promise<unknown> =>
    (tool as { invoke: (input: object) => Promise<unknown> }).invoke(input);
  for (const [about, prepare, call] of [
    ["the OpenAI Agents SDK", (tools: Tools) => tools, built],
    ["LangChain", classed, invoked],
  ] as const) {
    const held: object[] = [];
    const harness = stock(async (tools) => {
      // An SDK gives the model the error as text, so the agent goes on.
      await call(tools.release, { order: 2 }).catch(() => undefined);
      return "Order 1 is held.";
    }, {
      wire: (wiring, tools, fetch) => {
        const definitions = prepare(tools);
        held.push(definitions.release);
        wireTools(wiring, definitions);
        return [definitions, wireModel(wiring, fetch)];
      },
    });
    const result = await harness.run("hello", { faults: once });
    assert.ok(result.summary().includes(OUTSIDE("release")), `${about}: ${result.summary()}`);
    // A method of the class is the class's again, not the object's own.
    if (prepare === classed) assert.ok(held.every((tool) => !Object.hasOwn(tool, "_call")));
  }
});

test("a built-in tool that the agent keeps is refused, and the host's own shell is not changed", async () => {
  const disks: Disk[] = [];
  const harness = attach<Disk, { shell: { run: (action: object) => Promise<unknown> } }>(
    (env, wiring) => {
      disks.push(env);
      const shell = sdk.shellTool({ shell: env });
      wireTools(wiring, { shell });
      return shell;
    },
    {
      environment: () => new Disk(),
      send: async ({ shell }) => void (await shell.run({ commands: ["touch a"] }).catch(() => undefined)),
      commits: { shell: (env) => env.version },
    },
  );
  harness.goal("The request is answered", () => true);
  const delayed = [Fault.parse({ operation: "shell", kind: "delay", ms: 1 })];
  const result = await harness.run("go", { faults: delayed });
  assert.ok(result.summary().includes(OUTSIDE("shell")), result.summary());
  assert.deepEqual(disks.at(-1)?.files, []);
  await disks.at(-1)?.run({ commands: ["touch a"] });
  assert.deepEqual(disks.at(-1)?.files, ["a"]);
});

test("a wired tool may use the function of another within its own call", async () => {
  const harness = stock(turnByTurn, {
    script: (turn) => (turn.results.length > 0 ? "Order 1 is held." : { name: "hold", arguments: { order: 1 } }),
    wire: (wiring, tools, fetch) => {
      const definitions = {
        ...tools,
        hold: {
          ...tools.hold,
          execute: async (...args: unknown[]): Promise<string> => {
            await definitions.release.execute({ order: 2 });
            return tools.hold.execute(...args);
          },
        },
      };
      return [wireTools(wiring, definitions) as Tools, wireModel(wiring, fetch)];
    },
  });
  const row = await control(harness);
  assert.deepEqual([row.outcome, made(row)], ["Passed", [["hold", false]]]);
});

test("definitions that arms share are the host's again once the last of them ends", async () => {
  // A tool without state of its own can be one object for every arm, here four at once.
  let asked = 0;
  const execute = async (): Promise<string> => `price ${++asked}`;
  const shared = { price: { description: "Read a price.", execute } };
  const during = new Set<boolean>();
  const harness = attach<{ seen: string[] }, { ask: () => Promise<void> }>(
    (env, wiring) => {
      const { price } = wireTools(wiring, shared);
      if (!wiring.discovering) during.add(shared.price.execute === execute);
      return { ask: async () => void env.seen.push(await attempt(() => price.execute())) };
    },
    { environment: () => ({ seen: [] as string[] }), send: (agent) => agent.ask(), reads: ["price"] },
  );
  harness.invariant("The price is asked once", ({ seen }) => seen.length, { atMost: 1 });
  const found = await harness.explore("price?", { parallel: 4 });
  assert.equal(found.verdict, "passed");
  assert.deepEqual([...during], [false]);
  assert.equal(shared.price.execute, execute);
  // A frozen definition cannot be watched, and is wired all the same.
  const frozen = Object.freeze({ price: Object.freeze({ ...shared.price }) });
  const plain = attach<{ seen: string[] }, { ask: () => Promise<void> }>(
    (env, wiring) => {
      const { price } = wireTools(wiring, frozen);
      return { ask: async () => void env.seen.push(await attempt(() => price.execute())) };
    },
    { environment: () => ({ seen: [] as string[] }), send: (agent) => agent.ask(), reads: ["price"] },
  );
  plain.goal("The price is asked", ({ seen }) => seen.length === 1);
  (await plain.run("price?", { faults: [Fault.parse({ operation: "price", kind: "delay", ms: 1 })] })).assertPassed();
});

test("an agent used as a tool is stated, and its own model and tools are wired where it is built", async () => {
  const { default: OpenAI } = require("openai") as { default: new (options: object) => object };
  sdk.setTracingDisabled(true);
  const loop = async (tools: Tools, fetch: Fetch, signal: AbortSignal): Promise<unknown> => {
    const client = new OpenAI({ baseURL: "https://offline.invalid/v1", apiKey: "offline", maxRetries: 0, fetch });
    const model = new sdk.OpenAIChatCompletionsModel(client, "m");
    const own = Object.entries(tools).map(([name, options]) => agentTool({ name, ...options }));
    const desk = new sdk.Agent({ name: "desk", instructions: "You hold stock.", tools: own, model });
    const asked = desk.asTool({ toolName: "desk", toolDescription: "Ask the desk." });
    const front = new sdk.Agent({ name: "front", instructions: "You pass requests on.", tools: [asked], model });
    return (await sdk.run(front, "Hold a unit for order 1", { signal })).finalOutput;
  };
  const row = await control(
    stock(loop, {
      script: (turn) => {
        if (turn.instructions.includes("hold stock")) return releaseAndHold(turn);
        if (turn.results.length > 0) return "Order 1 is held.";
        return { name: "desk", arguments: { input: "Hold a unit for order 1" } };
      },
      wire: (wiring, tools, fetch) => {
        wiring.offer([{ name: "desk" }]);
        return [wireTools(wiring, tools) as Tools, wireModel(wiring, fetch)];
      },
    }),
  );
  assert.deepEqual(made(row), [["release", true], ["hold", true]]);
  assert.equal(row.events.filter((e) => e.kind === "call" && e.name === "model").length, 4);
  assert.equal(row.outcome, "Passed");
});

test("the built-in tools of the Vercel AI SDK that its host runs are wired like its own", async () => {
  const heard: Record<string, unknown>[][] = [];
  const disks: Disk[] = [];
  const { generateText, isStepCount } = require("ai") as {
    generateText: (options: object) => Promise<{ text: string }>;
    isStepCount: (count: number) => unknown;
  };
  const harness = attach<Disk, { ask: (signal: AbortSignal) => Promise<unknown> }>(
    (env, wiring) => {
      disks.push(env);
      const tools = wireTools(wiring, {
        shell: provider.tools.shell({ execute: ({ action }: { action: { commands: string[] } }) => env.run(action) }),
      });
      const fetch = wireModel(wiring, answering([[runs(1, "touch a")]], heard));
      const model = createOpenAI({ baseURL: "https://offline.invalid/v1", apiKey: "offline", fetch }).responses("m");
      const options = { model, tools, prompt: "go", stopWhen: isStepCount(5), maxRetries: 0 };
      return { ask: (abortSignal) => generateText({ ...options, abortSignal }) };
    },
    {
      environment: () => new Disk(),
      send: (agent, _prompt, signal) => agent.ask(signal),
      commits: { shell: (env) => env.version },
    },
  );
  harness.goal("The request is answered", () => true);
  const lost = [Fault.parse({ operation: "shell", kind: "response_loss" })];
  const { results } = (await harness.run("go", { faults: lost })).run;
  assert.deepEqual(results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.deepEqual(disks.slice(1).map((disk) => disk.files), [["a"], ["a"]]);
  assert.equal(results[1]?.events.filter((e) => e.kind === "inject").length, 1);
});
