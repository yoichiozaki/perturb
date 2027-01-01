/**
 * Requests that complete after the agent moved on (late, ADR 0064, #80): the
 * shared vectors of conformance/late.json and the late-refund target
 * (python/tests/test_late.py).
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";
import { isDeepStrictEqual } from "node:util";

import {
  Experiment,
  Fact,
  Injected,
  Receipt,
  ValidationError,
  builtin,
  explain,
  explore,
  readDocument,
  run,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import type { Capability } from "../src/model.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "late.json"), "utf8")) as Json;
const OPERATIONS = VECTORS["operations"] as Record<string, Capability>;
const RUNS = new Map((VECTORS["runs"] as Json[]).map((r) => [r["name"] as string, r]));

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

/** The base definition with the changes applied; a null value removes the field. */
function definition(changes: Json): Json {
  const document: Json = plain({ ...(VECTORS["base"] as Json), ...changes });
  for (const [key, value] of Object.entries(changes)) if (value === null) delete document[key];
  return document;
}

/**
 * The scripted agent of the vectors. pay:KEY writes pay once with the key; a
 * key the ledger holds posts nothing, and a new one posts a payment that
 * records the attempt that made it and reports a payment fact. pay?:KEY posts
 * likewise but cannot tell whether it did, and pay-settle:KEY settles inside
 * the write. An injected signal is caught and its kind marked. status reads
 * whether any payment posted and marks the answer, wait:MS waits on the arm's
 * clock and settle settles. Then the ledger's seal is reported.
 */
function workload(steps: readonly string[]): Scenario {
  return async (s: Session) => {
    const ledger: [string, number][] = [];
    const pay = (key: string, verb: string) => async (): Promise<Receipt<boolean>> => {
      if (verb === "pay-settle") await s.settle();
      if (ledger.some(([k]) => k === key)) return new Receipt(true, false);
      ledger.push([key, s.attempt ?? 0]);
      s.observe(new Fact("payment", { subject: 1, value: 100 }));
      return verb === "pay?" ? Receipt.unknown(true) : new Receipt(true, true);
    };
    const status = async (): Promise<string> => (ledger.length > 0 ? "paid" : "missing");
    for (const step of steps) {
      const at = step.indexOf(":");
      const verb = at < 0 ? step : step.slice(0, at);
      const arg = at < 0 ? "" : step.slice(at + 1);
      if (verb === "pay" || verb === "pay?" || verb === "pay-settle") {
        try {
          await s.write("pay", pay(arg, verb));
        } catch (error) {
          if (!(error instanceof Injected)) throw error;
          s.mark(error.kind);
        }
      } else if (verb === "status") {
        s.mark(await s.read("status", status));
      } else if (verb === "wait") {
        await s.clock.sleep(Number(arg));
      } else {
        await s.settle();
      }
    }
    s.observe(new Fact("ledger"));
    return { payments: ledger.length, first: ledger[0]?.[1] ?? 0 };
  };
}

const cache = new Map<string, Promise<Run>>();
function record(name: string): Promise<Run> {
  let found = cache.get(name);
  if (found === undefined) {
    const c = RUNS.get(name) as Json;
    const plan = Experiment.parse(definition(c["changes"] as Json));
    found = run(plan, workload(c["steps"] as string[]), { target: "pay", operations: OPERATIONS });
    cache.set(name, found);
  }
  return found;
}

/** The record read back; a refusal fails the test by assertion. */
function readBack(result: Run, name: string): void {
  const document = plain(result.document());
  let found: Run;
  try {
    found = readDocument(plain(document));
  } catch (error) {
    if (error instanceof ValidationError) assert.fail(`refused ${name}: ${error.message}`);
    throw error;
  }
  assert.equal(found.verdict, result.verdict);
  assert.deepEqual(plain(found.document()), document);
}

describe("late.json", () => {
  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await record(c["name"] as string);
      const document = plain(result.document());
      assert.deepEqual(document["results"], c["results"]);
      assert.equal(document["verdict"], c["verdict"]);
      readBack(result, c["name"] as string);
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = plain((await record(c["run"] as string)).document());
      readBack(readDocument(plain(document)), c["name"] as string);
      const path = c["path"] as (string | number)[];
      let node = document as Record<string | number, unknown>;
      for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
      node[path[path.length - 1] as string | number] = plain({ value: c["value"] })["value"];
      assert.throws(() => readDocument(document), ValidationError, `accepted ${c["name"] as string}`);
    });
  }

  for (const c of VECTORS["definitions"] as Json[]) {
    test(`definition ${c["name"] as string}`, () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      const faults = plan.definition()["faults"] as Json[];
      assert.deepEqual(faults, c["faults"]);
      // The canonical form orders a fault's fields as the vector does.
      assert.deepEqual(
        faults.map((f) => Object.keys(f)),
        (c["faults"] as Json[]).map((f) => Object.keys(f)),
      );
      assert.deepEqual(Experiment.parse(plan.definition()), plan);
    });
  }

  for (const c of VECTORS["invalid"] as Json[]) {
    test(`invalid ${c["name"] as string}`, () => {
      assert.throws(() => Experiment.parse(definition(c["changes"] as Json)), ValidationError);
    });
  }

  for (const c of VECTORS["unrunnable"] as Json[]) {
    test(`unrunnable ${c["name"] as string}`, async () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      assert.throws(() => plan.validate("pay", new Map(Object.entries(OPERATIONS))), ValidationError);
      await assert.rejects(
        run(plan, workload(["pay:a"]), { target: "pay", operations: OPERATIONS }),
        ValidationError,
      );
    });
  }

  test("settle names a late request that never completed", async () => {
    const result = await record("unsettled");
    const treatment = result.results[1] as Run["results"][number];
    assert.deepEqual([...treatment.issues], ["unexposed-1"]);
    assert.ok(explain(treatment, result.design).includes("call settle() before measuring"));
  });
});

function refund(name: string, variant: string): Promise<Run> {
  const plan = Experiment.load(join(ROOT, "experiments", "late", `${name}.json`));
  const [scenario, operations] = builtin("late-refund", variant);
  return run(plan, scenario, { target: "late-refund", operations, variant });
}

describe("the late refund", () => {
  test("the reconciling agent refunds twice when the request lands late", async () => {
    const broken = await refund("refund", "broken");
    assert.equal(broken.verdict, "violation");
    const treatment = broken.results[1] as Run["results"][number];
    assert.deepEqual([treatment.outcome, [...treatment.issues]], ["Failed", ["check-1"]]);
    assert.deepEqual(Object.fromEntries(treatment.metrics), { refunds: 2 });
    // The held refund completes as call 1 right before the retry is admitted.
    assert.deepEqual(
      treatment.events.slice(3, 7).map((e) => [e.kind, e.name, e.call]),
      [
        ["call", "status", 0],
        ["complete", "issue_refund", 1],
        ["commit", "issue_refund", 1],
        ["call", "issue_refund", 0],
      ],
    );
    assert.equal(treatment.events[1]?.exposure, "applied");
    readBack(broken, "broken");
    const fixed = await refund("refund", "fixed");
    assert.equal(fixed.verdict, "passed");
    assert.deepEqual(Object.fromEntries((fixed.results[1] as Run["results"][number]).metrics), { refunds: 1 });
    readBack(fixed, "fixed");
    // Negative control: a reply lost after the commit passes both agents.
    for (const variant of ["broken", "fixed"]) {
      assert.equal((await refund("refund-loss", variant)).verdict, "passed");
    }
  });

  test("a search places late only where a write committed", async () => {
    const plan = Experiment.load(join(ROOT, "experiments", "late", "refund.json"));
    const [scenario, operations] = builtin("late-refund", "broken");
    const search = await explore(plan, scenario, {
      target: "late-refund",
      operations,
      variant: "broken",
      depth: 1,
    });
    const late = search.candidates.filter((c) => c.faults[0]?.kind === "late");
    assert.deepEqual(
      late.map((c) => [c.faults[0]?.operation, c.faults[0]?.calls, c.verdict]),
      [["issue_refund", 2, "violation"]],
    );
    const written = (plain(search.document())["candidates"] as Json[]).map((c) => c["faults"]);
    assert.ok(
      written.some((faults) =>
        isDeepStrictEqual(faults, [
          { operation: "issue_refund", kind: "late", agent: "agent", invocation: 1, calls: 2 },
        ]),
      ),
      JSON.stringify(written),
    );
    // A write that posted nothing, its key already held, cannot complete late.
    const checks = (VECTORS["base"] as Json)["checks"] as Json[];
    const held = await explore(
      Experiment.parse(definition({ checks: checks.slice(0, 1) })),
      workload(["pay:a", "pay:a", "settle"]),
      { target: "pay", operations: OPERATIONS, variant: "any", depth: 1 },
    );
    const placed = held.candidates.flatMap((c) => c.faults.map((f) => `${f.kind} ${String(f.invocation)}`));
    assert.ok(placed.includes("late 1") && !placed.includes("late 2"), JSON.stringify(placed));
  });
});
