/**
 * The canonical bytes of perturb.dev/v3alpha1 documents (ADR 0080,
 * conformance/encoding.json). Every comparison is of text: a parsed one would
 * pass an encoder that breaks the rules.
 */

import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { join } from "node:path";
import { suite, test } from "node:test";

import { Exploration, explore, orderedDefinition } from "../src/exploration.js";
import { builtin, run } from "../src/index.js";
import { Experiment, Float, JsonFloat, V3, canonicalJson, decode, evidenceJson, pythonJson } from "../src/model.js";
import { readExploration, readRecord } from "../src/reader.js";
import { report, reportExploration, reportPool, reportSearchComparison } from "../src/report.js";
import { ROOT } from "./support.js";

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "encoding.json"), "utf8")) as {
  cases: { name: string; value: unknown; expected: string }[];
};

/** value with the members of every object in reverse. */
function reversed(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(reversed);
  if (typeof value !== "object" || value === null || value instanceof Float || value instanceof JsonFloat) return value;
  return Object.fromEntries(Object.entries(value).reverse().map(([key, item]) => [key, reversed(item)]));
}

async function inFolder(body: (directory: string) => Promise<void>): Promise<void> {
  const directory = mkdtempSync(join(ROOT, "typescript", "dist", "encoding-"));
  try {
    await body(directory);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

const read = (...parts: string[]): string => readFileSync(join(...parts), "utf8");

function oversizedUnreachableV1Finding(size: number): Experiment {
  const plan = Experiment.load(join(ROOT, "experiments/refund.json"));
  return new Experiment(
    plan.name, plan.target, "x".repeat(size), plan.faults, plan.checks, plan.trials, plan.seed,
    plan.maxCalls, plan.deadlineMs, plan.apiVersion,
  );
}

test("oversized unreachable v1 finding is compact or refused", async () => {
  const base = oversizedUnreachableV1Finding(0);
  const overhead = Buffer.byteLength(pythonJson(orderedDefinition(base.definition()), "compact"));
  const plan = oversizedUnreachableV1Finding(65536 - overhead - 10);
  const definition = orderedDefinition(plan.definition());
  const compact = pythonJson(definition, "compact");
  assert.ok(Buffer.byteLength(compact) <= 65536);
  assert.ok(Buffer.byteLength(pythonJson(definition, "indented")) > 65536);
  const exploration = new Exploration(plan, "test", 1, 1, "passed", [], true);
  Object.defineProperty(exploration, "findings", { value: [plan] });
  await inFolder(async (directory) => {
    reportExploration(exploration, directory);
    assert.deepEqual(readFileSync(join(directory, "finding-1.json")), Buffer.from(compact));
    const tooLarge = oversizedUnreachableV1Finding(65536);
    assert.ok(Buffer.byteLength(pythonJson(orderedDefinition(tooLarge.definition()), "compact")) > 65536);
    const refused = new Exploration(tooLarge, "test", 1, 1, "passed", [], true);
    Object.defineProperty(refused, "findings", { value: [tooLarge] });
    assert.throws(() => reportExploration(refused, join(directory, "refused")), /even compact/);
  });
});

suite("encoding", () => {
  test("the vectors are not empty", () => assert.ok(VECTORS.cases.length > 0));

  for (const { name, value, expected } of VECTORS.cases) {
    test(`vector ${name}`, () => {
      assert.equal(canonicalJson(value), expected);
      assert.equal(canonicalJson(reversed(value)), expected);
    });
  }

  test("the vectors fail an encoder that keeps the order it is given", () => {
    const kept = VECTORS.cases.filter(({ value, expected }) => JSON.stringify(value) === expected);
    assert.deepEqual(kept.map(({ name }) => name), []);
  });

  test("a decoded float and a Float are ECMAScript numbers, and no number is infinite", () => {
    assert.equal(canonicalJson(decode('{"b":1.0,"a":1e-7,"c":-0.0}')), '{"a":1e-7,"b":1,"c":0}');
    assert.equal(canonicalJson([new Float(1), new Float(0.00001), new Float(1e16)]), "[1,0.00001,10000000000000000]");
    for (const x of [NaN, Infinity, -Infinity, new Float(NaN), new Float(Infinity), new JsonFloat("1e400")]) {
      assert.throws(() => canonicalJson({ x }), /finite numbers only/);
    }
  });

  test("a bigint keeps every digit and never takes an exponent", () => {
    assert.equal(
      canonicalJson([9007199254740993n, -9007199254740993n, 10n ** 21n, 0n]),
      "[9007199254740993,-9007199254740993,1000000000000000000000,0]",
    );
  });

  test("keys that look like fields are sorted as data in a data map", () => {
    const manifest = { manifest: "m", name: "n", apiVersion: "v", 9: "9", 10: "10" };
    assert.equal(
      canonicalJson({ manifest, results: [{ metrics: { trial: 1, arm: 2 }, trial: 1 }] }),
      '{"results":[{"trial":1,"metrics":{"arm":2,"trial":1}}],' +
        '"manifest":{"10":"10","9":"9","apiVersion":"v","manifest":"m","name":"n"}}',
    );
  });

  test("a check writes its kind first and a fault its operation", () => {
    const value = {
      checks: [{ max: 3, operation: "search", kind: "calls" }],
      faults: [{ kind: "fail", operation: "search" }],
      hypothesis: "h",
    };
    assert.equal(
      canonicalJson(value),
      '{"hypothesis":"h","faults":[{"operation":"search","kind":"fail"}],' +
        '"checks":[{"kind":"calls","operation":"search","max":3}]}',
    );
  });

  test("the manifest of a search comparison is evidence and keeps its place", () => {
    const value = { reasons: [], manifest: [{ after: null, before: "a", entry: "model" }], persisting: [], new: [] };
    assert.equal(
      canonicalJson(value),
      '{"new":[],"persisting":[],"reasons":[],"manifest":[{"entry":"model","before":"a","after":null}]}',
    );
  });

  test("every JSON file of a v3 run, pool, search and comparison is canonical", async () => {
    await inFolder(async (directory) => {
      const plan = Experiment.load(join(ROOT, "experiments/attempts/inflight.json"));
      assert.equal(plan.apiVersion, V3);
      const host = (variant: "fixed" | "broken") => {
        const [scenario, operations] = builtin(plan.target, variant);
        return [scenario, { target: plan.target, operations, variant, manifest: { z: "1", model: variant } }] as const;
      };
      const broken = await run(plan, ...host("broken"));
      const fixed = await run(plan, ...host("fixed"));
      const pooled = join(directory, "pool");
      const single = join(directory, "run");
      report(fixed, single, broken);
      reportPool([fixed], pooled, [broken]);
      const searches = [];
      for (const variant of ["broken", "fixed"] as const) {
        const found = await explore(plan, host(variant)[0], { ...host(variant)[1], depth: 1 });
        reportExploration(found, join(directory, variant));
        searches.push(found);
      }
      const [before, after] = searches;
      assert.ok(before !== undefined && after !== undefined && before.findings.length > 0);
      const changes = join(directory, "changes");
      reportSearchComparison(before, after, changes);

      const written = readdirSync(directory, { recursive: true, encoding: "utf8" }).filter((n) => n.endsWith(".json"));
      const names = new Set(written.map((n) => n.split(/[\\/]/).at(-1)));
      for (const name of ["run", "stats", "comparison", "pool", "explore", "finding-1", "changes"]) {
        assert.ok(names.has(`${name}.json`), name);
      }
      for (const name of written) {
        const text = read(directory, name);
        // Reversed, so that a writer that only preserves an order fails.
        assert.equal(canonicalJson(reversed(JSON.parse(text))), text, name);
      }
      assert.match(
        read(single, "run.json"),
        /"design":\{"apiVersion":"perturb\.dev\/v3alpha1","name":.*"faults":.*"checks":.*"trials":.*,"manifest":\{"model":"fixed",.*"z":"1"\}\}$/,
      );
      assert.match(read(single, "stats.json"), /"failure_rate":0,/);
      assert.ok(read(single, "report.html").includes(read(single, "run.json").replaceAll("<", "\\u003c")));
      assert.deepEqual(readRecord(join(single, "run.json")).document(), fixed.document());
      assert.deepEqual(readExploration(join(directory, "broken", "explore.json")).document(), before.document());
    });
  });

  test("a v1 run and search keep Python's form", async () => {
    await inFolder(async (directory) => {
      const plan = Experiment.load(join(ROOT, "experiments/attempts/inflight-v1.json"));
      const [scenario, operations] = builtin(plan.target, "broken");
      const host = { target: plan.target, operations, variant: "broken" };
      const result = await run(plan, scenario, host);
      report(result, join(directory, "run"));
      const text = read(directory, "run", "run.json");
      assert.equal(text, pythonJson(result.document(), "compact"));
      assert.ok(text.includes('"deadline_ms":300000,"apiVersion":"perturb.dev/v1"'));
      assert.match(read(directory, "run", "stats.json"), /^\{\r?\n {2}"planned": .*"failure_rate": \d\.\d/s);
      const searched = Experiment.load(join(ROOT, "experiments/explore/refund.json"));
      const [refund, writes] = builtin(searched.target, "broken");
      const found = await explore(searched, refund, {
        target: searched.target,
        operations: writes,
        variant: "broken",
        depth: 1,
      });
      reportExploration(found, join(directory, "search"));
      for (const name of ["explore.json", "finding-1.json"]) {
        assert.match(read(directory, "search", name), /^\{\r?\n {2}"apiVersion": "perturb\.dev\/v1",/);
      }
      assert.equal(evidenceJson(plan.apiVersion, [new Float(1)], "compact"), "[1.0]");
    });
  });
});
