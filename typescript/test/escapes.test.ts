/**
 * An exception that leaves the scenario decides its arm by the signal's identity
 * (R-OUT-6, R-OUT-7), with the shared cases of conformance/escapes.json.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { Experiment, Injected, explore, readDocument, run, type Session } from "../src/index.js";
import { ROOT } from "./support.js";

type Shape = string | { readonly group: readonly Shape[] };

interface Case {
  readonly name: string;
  readonly raise: Shape;
  readonly outcome: string;
  readonly issues: readonly string[];
  readonly rows: number;
  readonly verdict: string;
  readonly skip?: { readonly [runtime: string]: string };
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "escapes.json"), "utf8")) as {
  readonly definition: { readonly [key: string]: unknown };
  readonly cases: readonly Case[];
};
const PLAN = Experiment.parse(VECTORS.definition);
const operations = { get: "read" } as const;

const ok = async (): Promise<string> => "ok";

/** A signal that an earlier run raised and the host kept. */
async function stale(): Promise<Injected> {
  const kept: Injected[] = [];
  await run(
    PLAN,
    async (s: Session) => {
      try {
        await s.read("get", ok);
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
        kept.push(error);
      }
      return { ok: 1 };
    },
    { target: "probe", operations },
  );
  return kept[0] as Injected;
}

function build(shape: Shape, signal: Injected, earlier: Injected): unknown {
  if (typeof shape !== "string") {
    return new AggregateError(
      shape.group.map((s) => build(s, signal, earlier)),
      "members",
    );
  }
  switch (shape) {
    case "signal":
      return signal;
    case "stale":
      return earlier;
    case "constructed":
      return new Injected("fail");
    case "error":
      return new RangeError("the host's own error");
    case "cancel":
      return new DOMException("This operation was aborted", "AbortError");
    default:
      throw new Error(`unknown shape ${shape}`);
  }
}

async function escaping(shape: Shape): Promise<(s: Session) => Promise<{ [key: string]: number }>> {
  const earlier = await stale();
  return async (s: Session) => {
    try {
      await s.read("get", ok);
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      throw build(shape, error, earlier);
    }
    return { ok: 1 };
  };
}

for (const c of VECTORS.cases.filter((v) => v.skip?.["typescript"] === undefined)) {
  test(`an escaped exception decides its arm: ${c.name}`, async () => {
    const result = await run(PLAN, await escaping(c.raise), { target: "probe", operations });
    assert.equal(result.results.length, c.rows);
    const treatment = result.results[1];
    assert.ok(treatment !== undefined);
    assert.deepStrictEqual([treatment.outcome, treatment.issues], [c.outcome, c.issues]);
    assert.notEqual(treatment.error, undefined);
    assert.equal(result.verdict, c.verdict);
    // The runtime's own reader accepts every record it writes.
    readDocument(JSON.parse(JSON.stringify(result.document())));
  });
}

test("a cancellation inside the scenario does not end an exploration", async () => {
  // One trial: with two, the baseline's own treatment would end it (#54).
  const plan = Experiment.parse({ ...VECTORS.definition, trials: 1 });
  const found = await explore(plan, await escaping("cancel"), { target: "probe", operations, depth: 1 });
  assert.equal(found.control, "passed");
  assert.deepStrictEqual(
    found.candidates[0]?.evidence.map((r) => r.outcome),
    ["Passed", "Infrastructure Error"],
  );
});

test("a failing scenario keeps its own exception when its work is unjoined", async () => {
  const cause = new RangeError("the real cause");
  const result = await run(
    PLAN,
    async (s: Session) => {
      void s.spawn(() => new Promise((resolve) => setTimeout(resolve, 1000)));
      throw cause;
    },
    { target: "probe", operations },
  );
  const control = result.results[0];
  assert.equal(control?.outcome, "Infrastructure Error");
  assert.equal(control?.error, cause);
});
