/**
 * Virtual time for the members of a gather (ADR 0065, #81): the shared
 * vectors in conformance/concurrent.json and the lease target
 * (python/tests/test_concurrent.py).
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Injected,
  Receipt,
  ValidationError,
  builtin,
  readDocument,
  run,
  type Run,
  type RunOptions,
  type Scenario,
  type Session,
} from "../src/index.js";
import type { Capability } from "../src/model.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };
type Row = Run["results"][number];

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "concurrent.json"), "utf8")) as Json;
const OPERATIONS = VECTORS["operations"] as Record<string, Capability>;

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(changes: Json): Json {
  const document = plain(VECTORS["definition"]);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) delete document[key];
    else document[key] = plain({ value })["value"];
  }
  return document;
}

/** Apply edits as Python does: a removed list item shifts the rest. */
function edit(document: Json, edits: readonly Json[]): Json {
  for (const change of edits) {
    const path = change["path"] as (string | number)[];
    let node = document as Record<string | number, unknown>;
    for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
    const last = path[path.length - 1] as string | number;
    if (change["remove"]) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: change["value"] })["value"];
    }
  }
  return document;
}

/**
 * The scripted members of the vectors: sleep waits on the arm's clock, loop
 * waits 1 ms that many times, call and write make the call (a write commits),
 * slow makes a call of slow whose action waits that many ms on the clock, mark
 * records that mark, and an injected signal is caught unless the call says escape.
 */
function host(members: readonly (readonly [string, string | number][])[]): Scenario {
  return async (s: Session) => {
    let calls = 0;
    const member =
      (index: number, script: readonly [string, string | number][]) => async (): Promise<void> => {
        const agent = `m${index + 1}`;
        for (const [step, argument] of script) {
          if (step === "sleep") {
            await s.clock.sleep(argument as number);
            continue;
          }
          if (step === "loop") {
            for (let n = 0; n < (argument as number); n += 1) await s.clock.sleep(1);
            continue;
          }
          if (step === "mark") {
            s.mark(argument as string, { agent });
            continue;
          }
          calls += 1;
          try {
            if (step === "call" || step === "escape") {
              await s.call(argument as string, async () => "ok", { agent });
            } else if (step === "write") {
              await s.write(argument as string, async () => new Receipt(true, true), { agent });
            } else {
              await s.call(
                "slow",
                async () => {
                  await s.clock.sleep(argument as number);
                  return "ok";
                },
                { agent },
              );
            }
          } catch (error) {
            if (!(error instanceof Injected) || step === "escape") throw error;
          }
        }
      };
    await s.gather(...members.map((script, index) => member(index, script)));
    return { calls };
  };
}

const runs = new Map<string, Promise<Json>>();
function vectorRun(name: string): Promise<Json> {
  let found = runs.get(name);
  if (found === undefined) {
    const c = (VECTORS["runs"] as Json[]).find((r) => r["name"] === name) as Json;
    const plan = Experiment.parse(definition(c["changes"] as Json));
    found = run(plan, host(c["members"] as [string, string | number][][]), {
      target: plan.target,
      operations: OPERATIONS,
    }).then((result) => plain(result.document()));
    runs.set(name, found);
  }
  return found;
}

describe("concurrent.json", () => {
  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const document = await vectorRun(c["name"] as string);
      assert.deepEqual([document["verdict"], document["results"]], [c["verdict"], c["results"]]);
      assert.equal(readDocument(plain(document)).verdict, c["verdict"]);
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const original = await vectorRun(c["run"] as string);
      const document = edit(plain(original), c["edits"] as Json[]);
      assert.throws(
        () => readDocument(document),
        (error: unknown) => error instanceof ValidationError &&
          (c["error"] === undefined || error.message === c["error"]),
        `accepted ${c["name"] as string}`,
      );
      if (c["control"] !== undefined) {
        assert.equal(readDocument(edit(document, c["control"] as Json[])).verdict, original["verdict"]);
      }
    });
  }
});

function lease(name: string, variant: string, changes: Json = {}): Promise<Run> {
  const document = {
    ...(JSON.parse(readFileSync(join(ROOT, "experiments", "domains", `${name}.json`), "utf8")) as Json),
    ...changes,
  };
  const plan = Experiment.parse(Object.fromEntries(Object.entries(document).filter(([, v]) => v !== null)));
  const [scenario, operations] = builtin("lease", variant);
  return run(plan, scenario, { target: "lease", operations, variant });
}

function outcomes(result: Run): [string, string[]][] {
  return result.results.map((row) => [row.outcome, [...row.issues]]);
}

describe("the lease", () => {
  test("a stalled lease holder refunds twice without fencing", async () => {
    // Worker 1's refund stalls for 15,000 ms; worker 2 wakes at 12,000 ms,
    // takes the expired lease and refunds; worker 1's refund lands at 15,000.
    const broken = await lease("lease-expiry", "broken");
    const treated = broken.results[1] as Row;
    assert.deepEqual(
      [broken.verdict, treated.outcome, [...treated.issues], Object.fromEntries(treated.metrics)],
      ["violation", "Failed", ["check-1", "check-3"], { refunds: 2 }],
    );
    assert.deepEqual(
      treated.events.filter((e) => e.kind === "commit" && e.name === "issue_refund").map((e) => [e.name, e.agent, e.time]),
      [
        ["issue_refund", "worker-2", 12_000],
        ["issue_refund", "worker-1", 15_000],
      ],
    );
    // The late refund's fact names the call that slept, after worker 2's events.
    const slept = (
      treated.events.find((e) => e.kind === "call" && e.name === "issue_refund" && e.agent === "worker-1") as Row["events"][number]
    ).seq;
    assert.deepEqual(
      treated.facts.map((f) => [f.value, f.call]),
      [
        [2, slept + 5],
        [1, slept],
      ],
    );
    assert.ok((treated.facts[1]?.anchor ?? 0) > slept + 5);
    const fixed = await lease("lease-expiry", "fixed");
    const guarded = fixed.results[1] as Row;
    assert.deepEqual([fixed.verdict, Object.fromEntries(guarded.metrics)], ["passed", { refunds: 1 }]);
    assert.ok(guarded.events.some((e) => e.name === "fenced" && e.agent === "worker-1" && e.time === 15_000));
    for (const result of [broken, fixed]) {
      assert.equal(readDocument(plain(result.document())).verdict, result.verdict);
    }
  });

  test("a stall inside the lease passes both", async () => {
    // Negative control: a stall that ends before the lease does lets worker 2
    // find the refund posted, so neither variant refunds twice.
    for (const variant of ["broken", "fixed"]) {
      const result = await lease("lease-short", variant);
      assert.deepEqual(
        [result.verdict, Object.fromEntries((result.results[1] as Row).metrics)],
        ["passed", { refunds: 1 }],
      );
    }
  });

  test("without domains the standby cannot wait", async () => {
    // Negative control: without domains the members do not share a clock, so
    // the standby's wait is refused rather than run in an order timing chose.
    const result = await lease("lease-expiry", "broken", {
      domains: null,
      faults: [{ kind: "fail", operation: "status", agent: "worker-2" }],
    });
    assert.deepEqual(outcomes(result), [["Infrastructure Error", ["infrastructure"]]]);
  });
});

function go(workload: Scenario, extra: Json = {}, options: Partial<RunOptions> = {}): Promise<Run> {
  return run(Experiment.parse(definition(extra)), workload, {
    target: "concurrent",
    operations: OPERATIONS,
    ...options,
  });
}

const answer = async (): Promise<string> => "ok";

describe("members sharing the clock", () => {
  test("an operation's wait cannot pass the earliest wake-up", async () => {
    // The later sleeper registers first, so only the earliest wake-up, not
    // the first or the last registered, makes the slow call's wait a defect.
    const plan = Experiment.parse(definition({}));
    const result = await run(plan, host([[["sleep", 100]], [["sleep", 10]], [["slow", 50]]]), {
      target: plan.target,
      operations: OPERATIONS,
    });
    assert.deepEqual(outcomes(result), [["Infrastructure Error", ["infrastructure"]]]);
  });

  test("a member cannot sleep beside a spawned task", async () => {
    const workload: Scenario = async (s) => {
      const task = s.spawn(() => new Promise<void>((resolve) => setTimeout(resolve, 50)));
      await s.gather(async () => {
        await s.clock.sleep(1);
      });
      await task;
      return { calls: 0 };
    };
    assert.deepEqual(outcomes(await go(workload)), [["Infrastructure Error", ["infrastructure"]]]);
  });

  test("the scenario cannot sleep while a member runs", async () => {
    const workload: Scenario = async (s) => {
      const gathered = s.gather(
        async () => {
          await s.clock.sleep(5);
        },
        () => new Promise<void>((resolve) => setImmediate(resolve)),
      );
      gathered.catch(() => undefined);
      await Promise.resolve();
      await s.clock.sleep(1);
      await gathered;
      return { calls: 0 };
    };
    assert.deepEqual(outcomes(await go(workload)), [["Infrastructure Error", ["infrastructure"]]]);
  });

  test("a member that waits on another holds time until the deadline", async () => {
    // A wait the engine cannot see is a cycle: the member waiting on the event
    // runs as far as the scheduler knows, so the sleeper never wakes, and the
    // real deadline ends the arm instead of a spin.
    const workload: Scenario = async (s) => {
      let ready!: () => void;
      const event = new Promise<void>((resolve) => {
        ready = resolve;
      });
      await s.gather(
        () => event,
        async () => {
          await s.clock.sleep(100);
          ready();
        },
      );
      return { calls: 0 };
    };
    assert.deepEqual(outcomes(await go(workload, { deadline_ms: 300 })), [["Aborted", ["deadline"]]]);
  });

  test("a stop while members sleep records no later time", async () => {
    const workload: Scenario = async (s) => {
      await s.gather(
        async () => {
          await s.clock.sleep(500);
          await s.call("a", answer);
        },
        async () => {
          await s.call("b", answer);
          if (s.treatment) s.stop();
        },
      );
      return { calls: 0 };
    };
    const [control, treated] = (await go(workload, { faults: [{ kind: "outage", domain: "service", ms: 100 }] }))
      .results as [Row, Row];
    assert.deepEqual(
      control.events.filter((e) => e.kind === "call").map((e) => [e.name, e.time]),
      [
        ["b", 0],
        ["a", 500],
      ],
    );
    assert.deepEqual([treated.outcome, [...treated.issues]], ["Aborted", ["aborted"]]);
    // The release at 100 would be recorded only if the clock moved.
    assert.deepEqual(
      treated.events.map((e) => e.kind),
      ["outage", "call"],
    );
    assert.ok(treated.events.every((e) => e.time === 0));
  });

  test("a deferral that only a sleeper passes is ineffective", async () => {
    // R-ATTEMPT-2 (#106): the sleeping member has not finished, so the
    // deferred call lets it go first, but it records only a note before it
    // finishes. A note never counts, so the deferral changed nothing.
    const workload: Scenario = async (s) => {
      await s.gather(
        async () => {
          await s.call("a", answer);
        },
        async () => {
          await s.clock.sleep(100);
          s.note("woke");
        },
      );
      return { calls: 1 };
    };
    const treated = (await go(workload, { faults: [{ operation: "a", kind: "defer" }] })).results[1] as Row;
    assert.deepEqual(
      treated.events.map((e) => [e.kind, e.name, e.exposure]),
      [
        ["call", "a", null],
        ["inject", "defer", "ineffective"],
        ["note", "woke", null],
      ],
    );
    assert.deepEqual([treated.outcome, [...treated.issues]], ["Not Exercised", ["unexposed-1"]]);
  });
});
