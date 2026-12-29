/**
 * A request cancelled while its call owes an injection ends its arm as
 * Infrastructure Error (#48), with the shared cases of
 * conformance/cancellation.json; a request's own signal reaches the port; the
 * arm joins the work it cancels; and the caller's cancellation wins over a
 * finished judgment. The adapters' suites check that an aborted request is
 * neither sent nor answered by an injection.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  Port,
  readDocument,
  run,
  type Event,
  type Intervention,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import { ROOT } from "./support.js";

interface Step {
  readonly call?: string;
  readonly bound?: number;
  readonly gather?: readonly Step[];
}

interface Case {
  readonly name: string;
  readonly definition: { readonly [key: string]: unknown };
  readonly kinds: readonly string[];
  readonly steps: readonly Step[];
  readonly rows: readonly string[];
  readonly events: readonly string[];
  readonly forged?: { readonly [key: string]: unknown };
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "cancellation.json"), "utf8")) as {
  readonly cases: readonly Case[];
};
const operations = { x: "call", y: "call" } as const;
const ok = async (): Promise<string> => "ok";
// The handler waits until its request is cancelled, which it cannot see: the port's signal ends the wait.
const hang: Intervention = () => new Promise<"continue">(() => undefined);

function scenario(steps: readonly Step[]): Scenario {
  return async (s: Session) => {
    let errors = 0;
    const call = async (step: Step): Promise<void> => {
      try {
        if (step.bound !== undefined) {
          await new Port(s).call(step.call as string, ok, { signal: AbortSignal.timeout(step.bound) });
        } else {
          await s.call(step.call as string, ok);
        }
      } catch {
        errors += 1;
      }
    };
    for (const step of steps) {
      if (step.gather !== undefined) await s.gather(...step.gather.map((m) => () => call(m)));
      else await call(step);
    }
    return { errors };
  };
}

function format(e: Event): string {
  return [e.kind, e.name, ...(e.exposure !== null ? [e.exposure] : [])].join(" ");
}

for (const c of VECTORS.cases) {
  test(`a cancelled request that owes an injection ends its arm: ${c.name}`, async () => {
    const plan = Experiment.parse(c.definition, { custom: new Set(c.kinds) });
    const result = await run(plan, scenario(c.steps), {
      target: "cancel",
      operations,
      interventions: Object.fromEntries(c.kinds.map((k) => [k, hang])),
    });
    assert.deepStrictEqual(
      result.results.map((r) => r.outcome),
      c.rows,
    );
    assert.deepStrictEqual((result.results.at(-1) as Run["results"][number]).events.map(format), c.events);
    // The runtime's own reader accepts every record it writes, and refuses a
    // completed arm that ended before its selected injections.
    const document = JSON.parse(JSON.stringify(result.document())) as { results: Array<Record<string, unknown>> };
    readDocument(document);
    if (c.forged === undefined) return;
    const row = document.results.at(-1) as Record<string, unknown>;
    for (const [key, value] of Object.entries(c.forged)) {
      if (key === "events") row["events"] = (row["events"] as unknown[]).slice(0, value as number);
      else row[key] = value;
    }
    assert.throws(() => readDocument(document));
  });
}

const CHILD = Experiment.parse({
  apiVersion: "perturb.dev/v1",
  name: "cancel-child",
  target: "cancel",
  hypothesis: "A child that its arm cancels is joined before the arm is judged.",
  trials: 2,
  seed: 0,
  faults: [{ operation: "x", kind: "fail" }],
  checks: [{ kind: "max", metric: "errors", limit: 0 }],
});

/**
 * The scenario spawns a child that waits for the scenario's release, then
 * calls x: in a treatment the fail escapes, the arm cancels the child, and the
 * child cleans up for 10 ms and, with stops, stops the arm.
 */
function children(stops: boolean, cleaned: number[], seen: number[]): Scenario {
  return async (s: Session) => {
    seen.push(cleaned.length);
    let release!: () => void;
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    let started!: () => void;
    const ready = new Promise<void>((resolve) => {
      started = resolve;
    });
    const child = s.spawn(async () => {
      try {
        await new Promise<void>((resolve, reject) => {
          void released.then(resolve);
          s.signal.addEventListener("abort", () => reject(s.signal.reason as Error), { once: true });
          started();
        });
      } catch (error) {
        await new Promise((resolve) => setTimeout(resolve, 10));
        cleaned.push(s.number);
        if (stops) s.stop();
        throw error;
      }
    });
    await ready;
    await s.call("x", ok);
    release();
    await child;
    return { errors: 0 };
  };
}

test("a child that stops when its arm cancels it aborts the arm", async () => {
  const cleaned: number[] = [];
  const result = await run(CHILD, children(true, cleaned, []), { target: "cancel", operations });
  assert.deepStrictEqual(
    result.results.map((r) => r.outcome),
    ["Passed", "Aborted"],
  );
  assert.deepStrictEqual(result.results.at(-1)?.issues, ["aborted"]);
  assert.deepStrictEqual(cleaned, [1]);
});

test("a child that the arm cancels cleans up before the next arm", async () => {
  const cleaned: number[] = [];
  const seen: number[] = [];
  const result = await run(CHILD, children(false, cleaned, seen), { target: "cancel", operations });
  assert.deepStrictEqual(
    result.results.map((r) => r.outcome),
    ["Passed", "Failed", "Passed", "Failed"],
  );
  assert.deepStrictEqual(result.results.at(-1)?.issues, ["unhandled"]);
  assert.deepStrictEqual(seen, [0, 0, 1, 1]);
  assert.deepStrictEqual(cleaned, [1, 2]);
});

test("the caller's cancellation in the last judgment rejects the run", async () => {
  const controller = new AbortController();
  const reason = new Error("cancelled while judging");
  const definition = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "cancel-judged",
    target: "cancel",
    hypothesis: "The caller's cancellation wins over a finished judgment.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "x", kind: "delay", ms: 1 }],
    checks: [{ kind: "evaluator", name: "judge" }],
  });
  await assert.rejects(
    run(
      definition,
      async (s) => {
        await s.call("x", ok);
        return { errors: 0 };
      },
      {
        target: "cancel",
        operations,
        signal: controller.signal,
        evaluators: {
          judge: (observation) => {
            if (observation.treatment) controller.abort(reason);
            return true;
          },
        },
      },
    ),
    (error) => error === reason,
  );
});

test("the caller's cancellation wins over an arm that stopped", async () => {
  const controller = new AbortController();
  const reason = new Error("cancelled while stopping");
  const definition = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "cancel-stopped",
    target: "cancel",
    hypothesis: "The caller's cancellation wins over an arm that stopped.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "x", kind: "fail" }],
    checks: [{ kind: "max", metric: "errors", limit: 0 }],
  });
  await assert.rejects(
    run(
      definition,
      async (s) => {
        if (s.treatment) {
          controller.abort(reason);
          s.stop();
        }
        return { errors: 0 };
      },
      { target: "cancel", operations, signal: controller.signal },
    ),
    (error) => error === reason,
  );
});

test("the caller's cancellation in a judgment wins over a latched defect", async () => {
  const controller = new AbortController();
  const reason = new Error("cancelled while judging a latched arm");
  const definition = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "cancel-latched",
    target: "cancel",
    hypothesis: "The caller's cancellation wins over an arm that a defect ends.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "x", kind: "delay", ms: 1 }],
    checks: [{ kind: "evaluator", name: "judge" }],
  });
  await assert.rejects(
    run(
      definition,
      async (s) => {
        await s.call("x", ok);
        // The defect latches although the scenario catches it, so the arm ends
        // as Infrastructure Error after it is judged.
        if (s.treatment) await s.call("unregistered", ok).catch(() => undefined);
        return { errors: 0 };
      },
      {
        target: "cancel",
        operations,
        signal: controller.signal,
        evaluators: {
          judge: (observation) => {
            if (observation.treatment) controller.abort(reason);
            return true;
          },
        },
      },
    ),
    (error) => error === reason,
  );
});
