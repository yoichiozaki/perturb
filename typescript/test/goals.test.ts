// Checks that judge only controls (ADR 0053, #72): the shared vectors of
// conformance/goals.json.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { Experiment, Injected, decode, readDocument, run, type Capability, type Session } from "../src/index.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = decode(readFileSync(join(ROOT, "conformance/goals.json"), "utf8")) as unknown as {
  readonly definition: Json;
  readonly operations: Readonly<Record<string, Capability>>;
  readonly cases: readonly Json[];
  readonly forged: readonly Json[];
  readonly invalid: readonly Json[];
};
const PLAN = Experiment.parse(VECTORS.definition);

function byName(name: string): Json {
  return VECTORS.cases.find((c) => c["name"] === name) as Json;
}

async function record(c: Json) {
  const scenario = async (session: Session) => {
    try {
      await session.call("step", async () => "ok");
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      return { ...(c["treatment"] as Record<string, number>) };
    }
    return { ...(c["control"] as Record<string, number>) };
  };
  return run(PLAN, scenario, { target: "goal", operations: new Map(Object.entries(VECTORS.operations)) });
}

function refused(read: () => unknown): boolean {
  try {
    read();
  } catch {
    return true;
  }
  return false;
}

for (const c of VECTORS.cases) {
  test(`a goal judges only the controls: ${String(c["name"])}`, async () => {
    const result = await record(c);
    assert.deepEqual(
      result.results.map((r) => r.outcome),
      c["outcomes"],
    );
    assert.deepEqual(
      result.results.map((r) => [...r.issues]),
      c["issues"],
    );
    assert.equal(result.verdict, c["verdict"]);
    assert.equal(readDocument(JSON.parse(JSON.stringify(result.document()))).verdict, c["verdict"]);
  });
}

for (const forgery of VECTORS.forged) {
  test(`a forged goal is refused: ${String(forgery["name"])}`, async () => {
    const document = JSON.parse(JSON.stringify((await record(byName(forgery["case"] as string))).document())) as Json;
    const path = forgery["path"] as (string | number)[];
    let node = document as Record<string | number, unknown>;
    for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
    const last = path[path.length - 1] as string | number;
    if (forgery["value"] === null) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = forgery["value"];
    }
    assert.ok(refused(() => readDocument(document)));
  });
}

for (const invalid of VECTORS.invalid) {
  test(`an invalid goal is refused: ${String(invalid["name"])}`, () => {
    const definition: Json = {
      ...VECTORS.definition,
      apiVersion: invalid["apiVersion"] ?? VECTORS.definition["apiVersion"],
      checks: [invalid["check"]],
    };
    if (invalid["sampling"] === null) delete definition["sampling"];
    assert.ok(refused(() => Experiment.parse(definition)));
  });
}

test("the definition writes the arm after the limit", () => {
  const written = PLAN.definition();
  assert.deepEqual(written["checks"], VECTORS.definition["checks"]);
  assert.deepEqual(Object.keys((written["checks"] as Json[])[0] as Json), ["kind", "metric", "limit", "arm"]);
});
