/**
 * Facts and the closed fact checks count and permits (ADR 0026), on the
 * shared vectors in conformance/facts.json.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Fact,
  ValidationError,
  builtin,
  readDocument,
  run,
  type FactSlots,
  type Run,
  type Scenario,
} from "../src/index.js";
import { admit, decide } from "../src/obligations.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "facts.json"), "utf8")) as Json;

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(checks: unknown): Json {
  return { ...plain(VECTORS["base"]), checks, facts: plain(VECTORS["declarations"]) };
}

function facts(items: readonly Json[]): Fact[] {
  return items.flatMap((item) => {
    const { role, repeat, ...slots } = item;
    const fact = new Fact(role as string, slots as FactSlots);
    return Array.from({ length: (repeat as number | undefined) ?? 1 }, () => fact);
  });
}

function admitted(plan: Experiment, observed: readonly Fact[]): Fact[] {
  const kept: Fact[] = [];
  for (const fact of observed) {
    admit(plan, kept, fact);
    kept.push(fact);
  }
  return kept;
}

const cache = new Map<string, Promise<Run>>();
function stockRun(name: string): Promise<Run> {
  let found = cache.get(name);
  if (found === undefined) {
    const c = (VECTORS["runs"] as Json[]).find((r) => r["name"] === name) as Json;
    const plan = Experiment.load(join(ROOT, c["definition"] as string));
    const variant = c["variant"] as string;
    const [scenario, operations] = builtin(plan.target, variant);
    found = run(plan, scenario, { target: plan.target, operations, variant });
    cache.set(name, found);
  }
  return found;
}

/** Apply edits as Python does: a removed list item shifts the rest. */
function edit(document: Json, edits: readonly Json[]): Json {
  for (const change of edits) {
    const path = change["path"] as (string | number)[];
    let node = document as Record<string | number, unknown>;
    for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
    const last = path[path.length - 1] as string | number;
    if ("move" in change) {
      const [source, target] = change["move"] as [number, number];
      const list = node[last] as unknown[];
      list.splice(target, 0, ...list.splice(source, 1));
    } else if (change["remove"]) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: change["value"] })["value"];
    }
  }
  return document;
}

describe("facts.json", () => {
  for (const c of VECTORS["operators"] as Json[]) {
    test(`operator ${c["name"] as string}`, () => {
      const plan = Experiment.parse(definition(c["checks"]));
      const observed = admitted(plan, facts(c["observed"] as Json[]));
      assert.deepEqual(
        decide(plan, observed).map((d) => d.document()),
        c["decisions"],
      );
    });
  }

  for (const c of VECTORS["admission"] as Json[]) {
    test(`admission ${c["name"] as string}`, () => {
      const plan = Experiment.parse(definition(VECTORS["admission_checks"]));
      const observed = facts(c["observed"] as Json[]);
      const kept = admitted(plan, observed.slice(0, -1));
      const last = observed[observed.length - 1] as Fact;
      if (c["admitted"]) admit(plan, kept, last);
      else assert.throws(() => admit(plan, kept, last), ValidationError);
    });
  }

  for (const c of VECTORS["invalid"] as Json[]) {
    test(`invalid ${c["name"] as string}`, () => {
      const document = { ...definition([{ kind: "max", metric: "short", limit: 0 }]), ...plain(c["definition"]) };
      for (const name of (c["remove"] as string[] | undefined) ?? []) delete document[name];
      assert.throws(() => Experiment.parse(document), ValidationError);
    });
  }

  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await stockRun(c["name"] as string);
      assert.equal(result.verdict, c["verdict"]);
      const document = plain(result.document());
      assert.deepEqual(plain(readDocument(plain(document)).document()), document);
      const rows = document["results"] as Json[];
      const expected = c["treatment"] as Json | undefined;
      if (expected === undefined) {
        // Negative control: the same fault, judged by its end state alone,
        // passes the agent that sold the last unit twice. v1 rows keep no facts.
        assert.ok(rows.every((row) => !("facts" in row) && !("decisions" in row)));
        assert.ok(result.results.every((row) => row.facts.length === 0));
        return;
      }
      for (const row of rows) {
        const kept = row["facts"] as Json[];
        if (row["arm"] === "treatment") {
          assert.deepEqual(row["issues"], expected["issues"]);
          assert.deepEqual(kept.map((f) => f["role"]), expected["roles"]);
          assert.deepEqual(kept.map((f) => f["anchor"]), expected["anchors"]);
          assert.deepEqual(row["decisions"], expected["decisions"]);
        } else {
          // Without a fault the orders run one after the other: one hold.
          assert.deepEqual(kept.map((f) => f["role"]), ["unit", "hold", "ledger"]);
          assert.deepEqual(kept.map((f) => f["anchor"]), [0, 2, (row["events"] as unknown[]).length]);
          assert.ok((row["decisions"] as Json[]).every((d) => d["passed"]));
        }
      }
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = edit(plain((await stockRun(c["run"] as string)).document()), c["edits"] as Json[]);
      let found;
      try {
        found = readDocument(document);
      } catch (error) {
        if (!(error instanceof ValidationError)) throw error;
        assert.ok(!("accepted" in c), `refused ${c["name"] as string}: ${error.message}`);
        return;
      }
      assert.ok("accepted" in c, `accepted the forgery ${c["name"] as string}`);
      assert.equal(found.verdict, (c["accepted"] as Json)["verdict"]);
      assert.deepEqual(plain(found.document()), document);
    });
  }
});

async function sessionRun(scenario: Scenario, path = "experiments/stock/hold.json"): Promise<Run> {
  const plan = Experiment.load(join(ROOT, path));
  const [, operations] = builtin(plan.target, "fixed");
  return run(plan, scenario, { target: plan.target, operations });
}

describe("reporting facts", () => {
  test("a fact the definition does not allow is a host defect", async () => {
    const result = await sessionRun(async (s) => {
      s.observe(new Fact("unit", { subject: 1 }));
      // A framework may swallow the error; the defect still ends the arm.
      try {
        s.observe(new Fact("ghost"));
      } catch {
        // swallowed
      }
      return { short: 0 };
    });
    assert.equal(result.results.length, 1);
    const row = result.results[0];
    // The admitted fact before the defect is not kept: the row has no decision.
    assert.deepEqual(
      [row?.outcome, row?.issues, row?.facts, row?.decisions],
      ["Infrastructure Error", ["infrastructure"], [], []],
    );
    const document = plain(result.document());
    assert.deepEqual(plain(readDocument(document).document()), document);
    // Negative control: a declared fact in range is recorded.
    const kept = await sessionRun(async (s) => {
      s.observe(new Fact("unit", { subject: 1 }));
      s.observe(new Fact("ledger"));
      return { short: 0 };
    });
    assert.deepEqual(
      kept.results[0]?.facts.map((f) => f.role),
      ["unit", "ledger"],
    );
    assert.equal(kept.results[0]?.outcome, "Passed");
  });

  test("an anchored fact is refused", async () => {
    const result = await sessionRun(async (s) => {
      s.observe(new Fact("unit", { subject: 1, anchor: 1 }));
      return { short: 0 };
    });
    assert.equal(result.results[0]?.outcome, "Infrastructure Error");
  });

  test("a definition without declarations records no facts", async () => {
    const result = await sessionRun(async (s) => {
      s.observe(new Fact("anything", { subject: 200 }));
      return { short: 0 };
    }, "experiments/stock/hold-v1.json");
    assert.ok(result.results.every((row) => row.facts.length === 0));
    assert.equal(result.results[0]?.outcome, "Passed");
  });

  test("a definition round-trips its facts", () => {
    const plan = Experiment.load(join(ROOT, "experiments", "stock", "hold.json"));
    const document = plan.definition();
    const keys = Object.keys(document);
    assert.equal(keys[keys.indexOf("checks") + 1], "facts");
    assert.deepEqual(Experiment.parse(document), plan);
    assert.deepEqual((document["checks"] as Json[])[0], {
      kind: "permits",
      grant: ["unit", "release"],
      consume: ["hold"],
      scope: ["subject"],
      closed: "ledger",
    });
  });
});
