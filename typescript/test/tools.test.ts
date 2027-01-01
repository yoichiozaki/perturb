import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";

import { Experiment, Fault, Injected, ValidationError, attach, run } from "../src/index.js";
import { wireModel } from "../src/fetch.js";
import { assertWiredTools, instrumentTools, wireTools } from "../src/tools.js";
import { attempt, control, made, ownLoop, stock, type ChatCall, type Tools } from "./stock.js";

const require = createRequire(import.meta.url);
const { tool: aiTool, jsonSchema } = require("ai") as {
  tool: (options: object) => { execute: (...args: unknown[]) => Promise<unknown> };
  jsonSchema: (schema: object) => unknown;
};
const { tool: agentTool, RunContext } = require("@openai/agents") as {
  tool: (options: object) => { invoke: (context: object, input: string) => Promise<unknown> };
  RunContext: new () => object;
};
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
    apiVersion: "perturb.dev/v3alpha1",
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
    apiVersion: "perturb.dev/v3alpha1",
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
    apiVersion: "perturb.dev/v3alpha1",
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
  const execute = async (): Promise<string> => "refunded";
  for (const [definitions, error, message] of [
    [{ refund: constructed }, TypeError, /Tool 'refund' needs an execute or _call function/],
    [{ refund: { async *execute() { yield "refunded"; } } }, TypeError, /Tool 'refund' must not stream/],
    [{ refund: { name: "issue_refund", execute } }, ValidationError, /'refund' is 'issue_refund' to its framework; key it/],
    [[{ name: "refund", execute }], TypeError, /Pass a map of tool definitions/],
    [{ [Symbol("refund")]: { execute } }, ValidationError, /'Symbol\(refund\)' is not a valid operation name/],
  ] as const) {
    const harness = attach((_env: Ledger, wiring) => wireTools(wiring, definitions as unknown as Record<string, object>), {
      environment: () => new Ledger(),
      send: () => undefined,
    });
    await assert.rejects(harness.capabilities(), (raised: Error) => raised instanceof error && message.test(raised.message));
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
