import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";

import { Experiment, Injected, run } from "../src/index.js";
import { assertWiredTools, instrumentTools } from "../src/tools.js";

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
    const result = await run(experiment, async (session) => {
      let ledger = 0;
      const schema = { type: "object" as const, properties: {}, additionalProperties: false };
      if (sdk === "ai") {
        const ai = aiTool({ inputSchema: jsonSchema(schema), execute: async () => ++ledger });
        const wired = instrumentTools(session, { refund: ai }, { commits: { refund: () => ledger } });
        try {
          await wired.refund.execute({}, { toolCallId: "one", messages: [] });
        } catch (error) {
          assert.ok(error instanceof Injected);
        }
      } else {
        const lang = langTool(async () => String(++ledger), { name: "refund", description: "refund", schema });
        const wired = instrumentTools(session, { refund: lang }, { commits: { refund: () => ledger } });
        try {
          await wired.refund.invoke({});
        } catch (error) {
          assert.ok(error instanceof Injected);
        }
      }
      assert.equal(ledger, 1);
      return { done: 1, writes: ledger };
    }, { target: "tools", operations: { refund: "write" } });
    assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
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
  const result = await run(experiment, async (session) => {
    let ledger = 0;
    const options = {
      name: "refund",
      description: "refund",
      parameters: { type: "object", properties: {}, additionalProperties: false, required: [] },
      execute: async () => ++ledger,
    };
    const wired = instrumentTools(session, { refund: options }, { commits: { refund: () => ledger } });
    const tool = agentTool(wired.refund);
    await tool.invoke(new RunContext(), "{}");
    return { done: 1, writes: ledger };
  }, { target: "tools", operations: { refund: "write" } });
  assert.deepEqual(result.results.map((row) => row.outcome), ["Passed", "Passed"]);
  assert.ok(result.results[1]?.events.some((event) => event.kind === "inject"));
  assert.ok(result.results[1]?.events.some((event) => event.kind === "commit"));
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
