/**
 * Parallel tool calls run as a gather (ADR 0067, #83): the shared vectors of
 * conformance/parallel.json, the parallel target and the port's batch
 * (python/tests/test_parallel.py).
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import {
  Experiment,
  Injected,
  Port,
  Receipt,
  ValidationError,
  builtin,
  explore,
  readDocument,
  run,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import type { Capability } from "../src/model.js";
import { answer, parallel } from "../src/targets.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };
type Step = readonly [string, string | number];
interface Call {
  readonly index: number;
  readonly count?: number;
  readonly steps: readonly Step[];
}
interface Answer {
  readonly turn: number;
  readonly count: number;
  readonly calls: readonly Call[];
  readonly serial?: boolean;
  readonly gather?: boolean;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "parallel.json"), "utf8")) as Json;
const OPERATIONS = VECTORS["operations"] as Record<string, Capability>;
const RUNS = VECTORS["runs"] as Json[];
const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-parallel-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(changes: Json): Json {
  const document = plain(VECTORS["definition"]);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) delete document[key];
    else document[key] = value;
  }
  return document;
}

/** One turn of the event loop, as Python's asyncio.sleep(0). */
function yieldOnce(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

/**
 * A framework's tool loop: each answer of the model in turn, its calls
 * started in the order listed, each as a promise of its own, through one
 * port. A serial answer runs each call after the one before has finished; an
 * answer in a gather runs as the one member of a session.gather. Each action
 * yields once, so calls that run at once overlap.
 */
function host(answers: readonly Answer[]): Scenario {
  const reply = async (): Promise<string> => {
    await yieldOnce();
    return "ok";
  };
  const commit = async (): Promise<Receipt<boolean>> => {
    await yieldOnce();
    return new Receipt(true, true);
  };
  return async (s: Session) => {
    const port = new Port(s);
    let calls = 0;
    const tool = (steps: readonly Step[]) => async (): Promise<void> => {
      for (const [step, argument] of steps) {
        if (step === "sleep") {
          await s.clock.sleep(argument as number);
          continue;
        }
        calls += 1;
        try {
          if (step === "call") await s.call(argument as string, reply);
          else await s.write(argument as string, commit);
        } catch (error) {
          if (!(error instanceof Injected)) throw error;
        }
      }
    };
    const runAnswer = async (spec: Answer): Promise<void> => {
      const member = (call: Call): Promise<void> =>
        port.member(spec.turn, call.index, call.count ?? spec.count, tool(call.steps));
      if (spec.serial === true) {
        for (const call of spec.calls) await member(call);
        return;
      }
      const done = await Promise.allSettled(spec.calls.map(member));
      for (const result of done) {
        if (result.status === "rejected") throw result.reason;
      }
    };
    for (const spec of answers) {
      if (spec.gather === true) await s.gather(() => runAnswer(spec));
      else await runAnswer(spec);
    }
    return { calls };
  };
}

describe("parallel.json", () => {
  for (const c of RUNS) {
    test(`the calls of one answer run as a gather: ${c["name"] as string}`, async () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      const result = await run(plan, host(c["answers"] as Answer[]), {
        target: plan.target,
        operations: OPERATIONS,
      });
      const document = plain(result.document());
      assert.deepEqual([document["verdict"], document["results"]], [c["verdict"], c["results"]]);
      assert.equal(readDocument(plain(document)).verdict, c["verdict"]);
    });
  }
});

function hold(changes: Json = {}): Experiment {
  const raw = JSON.parse(readFileSync(join(ROOT, "experiments", "parallel", "hold.json"), "utf8")) as Json;
  return Experiment.parse({ ...raw, ...changes });
}

describe("the parallel target", () => {
  test("a deferred hold oversells through the broken ledger", async () => {
    for (const [variant, outcome, held] of [
      ["broken", "Failed", 2],
      ["fixed", "Passed", 1],
    ] as const) {
      const plan = hold();
      const [scenario, operations] = builtin("parallel", variant);
      const result = await run(plan, scenario, { target: "parallel", operations });
      const control = result.results[0] as Run["results"][number];
      const treatment = result.results[1] as Run["results"][number];
      assert.equal(control.outcome, "Passed", variant);
      assert.ok(control.events.filter((e) => e.kind === "call").every((e) => e.gather), variant);
      assert.deepEqual([treatment.outcome, treatment.metrics.get("held")], [outcome, held]);
      assert.deepEqual(
        treatment.events
          .filter((e) => e.kind !== "mark")
          .slice(0, 3)
          .map((e) => e.kind),
        ["call", "call", "inject"],
      );
    }
  });

  test("a search finds the deferred hold only in the broken ledger", async () => {
    let [scenario, operations] = builtin("parallel", "broken");
    let found = await explore(hold(), scenario, { target: "parallel", operations, depth: 1 });
    const violations = found.candidates.filter((c) => c.verdict === "violation");
    assert.deepEqual(
      violations.map((c) => c.faults.map((f) => [f.kind, f.operation, f.invocation])),
      [[["defer", "hold", 1]]],
    );
    [scenario, operations] = builtin("parallel", "fixed");
    found = await explore(hold(), scenario, { target: "parallel", operations, depth: 1 });
    assert.equal(found.verdict, "passed");
  });

  test("without the answer a search offers no defer and passes the broken ledger", async () => {
    // The negative control: a framework that runs the calls of an answer one
    // after another gives each a count of 1; the calls are no gather, so
    // nothing reorders them and the broken ledger never oversells.
    const serial = async <T>(port: Port, turn: number, calls: ReadonlyArray<() => Promise<T>>): Promise<T[]> => {
      const done: T[] = [];
      for (const call of calls) done.push(await port.member(turn, 0, 1, call));
      return done;
    };
    const [, operations] = builtin("parallel", "broken");
    const found = await explore(hold(), (s) => parallel(s, false, serial), {
      target: "parallel",
      operations,
      depth: 1,
    });
    assert.equal(found.verdict, "passed");
    assert.ok(!found.candidates.some((c) => c.faults.some((f) => f.kind === "defer")));
  });

  test("the command line runs and explores the target", () => {
    const definition = join(ROOT, "experiments", "parallel", "hold.json");
    const main = (...args: string[]): number | null =>
      spawnSync(process.execPath, [CLI, ...args], { cwd: ROOT, encoding: "utf8" }).status;
    assert.equal(main("run", definition, "--variant", "broken", "--out", join(SCRATCH, "b")), 1);
    assert.equal(main("run", definition, "--variant", "fixed", "--out", join(SCRATCH, "f")), 0);
    assert.equal(main("explore", definition, "--variant", "broken", "--depth", "1", "--out", join(SCRATCH, "e")), 1);
  });
});

function member(): Experiment {
  return Experiment.parse({
    apiVersion: "perturb.dev/v3",
    sampling: "scripted",
    name: "member",
    target: "member",
    hypothesis: "h",
    trials: 1,
    seed: 0,
    faults: [{ operation: "never", kind: "fail" }],
    checks: [{ kind: "max", metric: "calls", limit: 64 }],
  });
}

function go(workload: Scenario): Promise<Run> {
  return run(member(), workload, { target: "member", operations: { a: "call", never: "call" } });
}

describe("the port's batch", () => {
  const cases: ReadonlyArray<readonly [unknown, unknown, unknown, string]> = [
    [true, 0, 2, "A tool call's turn is an integer"],
    [0, 0, "2", "A tool call's count is an integer"],
    [0, 0, 0, "A tool call's count is 1 to 256, not 0"],
    [0, 0, 257, "A tool call's count is 1 to 256, not 257"],
    [-1, 0, 2, "A tool call's turn is 0 to 2147483647, not -1"],
    [0, -1, 2, "A tool call's index is 0 to 1, not -1"],
    [0, 1.5, 2, "A tool call's index is an integer"],
  ];
  for (const [turn, index, count, message] of cases) {
    test(`a turn, index or count out of range is an adapter defect: ${message}`, async () => {
      const seen: string[] = [];
      const result = await go(async (s) => {
        try {
          await new Port(s).member(turn as number, index as number, count as number, async () => undefined);
        } catch (error) {
          if (!(error instanceof TypeError || error instanceof ValidationError)) throw error;
          seen.push(error.message);
        }
        return { calls: 0 };
      });
      assert.deepEqual(seen, [message]);
      assert.equal(result.results[0]?.outcome, "Infrastructure Error");
    });
  }

  for (const [name, second, message] of [
    ["a count that differs from the batch's", [0, 1, 3], "Turn 0 has 2 tool calls, not 3"],
    ["an index that arrives twice", [0, 0, 2], "Tool call 0 of turn 0 arrived twice"],
  ] as const) {
    test(`${name} is an adapter defect`, async () => {
      const seen: string[] = [];
      const result = await go(async (s) => {
        const port = new Port(s);
        const first = port.member(0, 0, 2, async () => undefined);
        try {
          await port.member(second[0], second[1], second[2], async () => undefined);
        } catch (error) {
          if (!(error instanceof ValidationError)) throw error;
          seen.push(error.message);
        }
        await first;
        return { calls: 0 };
      });
      assert.deepEqual(seen, [message]);
      assert.equal(result.results[0]?.outcome, "Infrastructure Error");
    });
  }

  test("a call with a count of 1 runs as it is beside its turn's batch", async () => {
    const result = await go(async (s) => {
      const port = new Port(s);
      const waiting = port.member(0, 0, 2, async () => {
        await s.call("a", async () => "ok");
      });
      // Not a second index 0 of the batch, nor a count that differs from it.
      await port.member(0, 0, 1, async () => {
        await s.call("a", async () => "ok");
      });
      await waiting;
      return { calls: 2 };
    });
    const control = result.results[0] as Run["results"][number];
    assert.equal(control.outcome, "Passed");
    assert.deepEqual(
      control.events.map((e) => [e.name, e.gather]),
      [
        ["a", false],
        ["a", false],
      ],
    );
  });

  test("a call that arrives after its batch started runs alone", async () => {
    const result = await go(async (s) => {
      const port = new Port(s);
      let started!: () => void;
      const begun = new Promise<void>((resolve) => {
        started = resolve;
      });
      let open!: () => void;
      const gate = new Promise<void>((resolve) => {
        open = resolve;
      });
      const first = port.member(0, 0, 3, async () => {
        started();
        await gate;
        await s.call("a", async () => "ok");
      });
      const second = port.member(0, 1, 3, async () => {
        await s.call("a", async () => "ok");
      });
      await begun;
      await port.member(0, 2, 3, async () => {
        await s.call("a", async () => "ok");
      });
      open();
      await Promise.all([first, second]);
      return { calls: 3 };
    });
    const control = result.results[0] as Run["results"][number];
    assert.equal(control.outcome, "Passed");
    assert.deepEqual(
      control.events.map((e) => [e.name, e.gather]),
      [
        ["a", false],
        ["a", true],
        ["a", true],
      ],
    );
  });

  test("a call that arrives while its answer waits makes the answer wait again", async () => {
    const result = await go(async (s) => {
      const port = new Port(s);
      const call = async (): Promise<void> => {
        await s.call("a", async () => "ok");
      };
      // Each call arrives one turn after the one before: no two turns pass
      // without an arrival, so the three run as one gather.
      const tasks = [port.member(0, 0, 3, call)];
      await yieldOnce();
      tasks.push(port.member(0, 1, 3, call));
      await yieldOnce();
      tasks.push(port.member(0, 2, 3, call));
      await Promise.all(tasks);
      return { calls: 3 };
    });
    const control = result.results[0] as Run["results"][number];
    assert.equal(control.outcome, "Passed");
    assert.deepEqual(
      control.events.map((e) => e.gather),
      [true, true, true],
    );
  });

  test("a call that leaves while its answer waits leaves the answer", async () => {
    const order: string[] = [];
    const result = await go(async (s) => {
      const port = new Port(s);
      const call = async (): Promise<void> => {
        order.push("a");
        await s.call("a", async () => "ok");
      };
      // Call 1 of 3 arrives and leaves while it waits for the others, which
      // ends its batch: a later call of the turn opens a batch of its own.
      const request = new AbortController();
      const waiting = port.member(0, 1, 3, call, { signal: request.signal });
      await yieldOnce();
      const reason = new Error("cancelled");
      request.abort(reason);
      await assert.rejects(waiting, (error) => error === reason);
      await port.member(0, 0, 2, call);
      return { calls: order.length };
    });
    const control = result.results[0] as Run["results"][number];
    assert.equal(control.outcome, "Passed");
    assert.deepEqual(
      control.events.map((e) => [e.name, e.gather]),
      [["a", false]],
    );
  });

  test("a call that leaves after its batch started ends its part of the batch", async () => {
    const result = await go(async (s) => {
      const port = new Port(s);
      const call = async (): Promise<void> => {
        await s.call("a", async () => "ok");
      };
      const request = new AbortController();
      const leaving = port.member(0, 1, 2, call, { signal: request.signal });
      // Call 0 completes the batch, then call 1 leaves before it runs.
      const staying = port.member(0, 0, 2, call);
      const reason = new Error("cancelled");
      request.abort(reason);
      await assert.rejects(leaving, (error) => error === reason);
      await staying;
      // The batch ended with its last call: the turn takes a new count.
      await port.member(0, 0, 3, call);
      return { calls: 2 };
    });
    const control = result.results[0] as Run["results"][number];
    assert.equal(control.outcome, "Passed");
    assert.deepEqual(
      control.events.map((e) => [e.name, e.gather]),
      [
        ["a", true],
        ["a", false],
      ],
    );
  });

  test("a batch lasts until its last member ends", async () => {
    const seen: string[] = [];
    const result = await go(async (s) => {
      const port = new Port(s);
      let open!: () => void;
      const gate = new Promise<void>((resolve) => {
        open = resolve;
      });
      const tasks = [
        port.member(0, 0, 2, async () => {
          await s.call("a", async () => "ok");
        }),
        port.member(0, 1, 2, async () => {
          await s.call("a", async () => "ok");
          await gate;
        }),
      ];
      await tasks[0];
      try {
        await port.member(0, 0, 3, async () => undefined);
      } catch (error) {
        if (!(error instanceof ValidationError)) throw error;
        seen.push(error.message);
      }
      open();
      await Promise.all(tasks);
      return { calls: 2 };
    });
    assert.deepEqual(seen, ["Turn 0 has 2 tool calls, not 3"]);
    assert.equal(result.results[0]?.outcome, "Infrastructure Error");
  });

  test("an answer waits for all its calls and throws the first error in order", async () => {
    const orders: string[][] = [];
    const result = await go(async (s) => {
      const port = new Port(s);
      const order: string[] = [];
      orders.push(order);
      const first = new Error("first");
      const call =
        (name: string, error: Error | null) =>
        async (): Promise<void> => {
          await s.call("a", async () => "ok");
          order.push(name);
          if (error !== null) throw error;
        };
      await assert.rejects(
        answer(port, 0, [call("x", first), call("y", null), call("z", new Error("last"))]),
        (error) => error === first,
      );
      return { calls: order.length };
    });
    for (const order of orders) assert.deepEqual([...order].sort(), ["x", "y", "z"]);
    assert.equal(result.results[0]?.outcome, "Passed");
  });

  test("a member that ends after its answer started lets the other go", async () => {
    const result = await go(async (s) => {
      const port = new Port(s);
      const request = new AbortController();
      let started!: () => void;
      const begun = new Promise<void>((resolve) => {
        started = resolve;
      });
      const first = (): Promise<void> =>
        new Promise((_, reject) => {
          started();
          request.signal.addEventListener("abort", () => reject(request.signal.reason as Error));
        });
      const second = async (): Promise<void> => {
        await s.call("a", async () => "ok");
      };
      const tasks = [port.member(0, 0, 2, first), port.member(0, 1, 2, second)];
      await begun;
      const reason = new Error("cancelled");
      request.abort(reason);
      const done = await Promise.allSettled(tasks);
      assert.deepEqual(
        done.map((d) => (d.status === "rejected" ? d.reason : d.value)),
        [reason, undefined],
      );
      return { calls: 1 };
    });
    const control = result.results[0] as Run["results"][number];
    assert.equal(control.outcome, "Passed");
    assert.deepEqual(
      control.events.map((e) => [e.name, e.gather]),
      [["a", true]],
    );
  });
});
