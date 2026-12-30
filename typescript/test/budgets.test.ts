/**
 * Call budgets (perturb.dev/v3alpha1, ADR 0062, #77), on the shared vectors in
 * conformance/budgets.json: a calls check bounds the calls of an operation, and
 * an agent that loops until the call cap stops it fails that check instead of
 * ending the run.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Fact,
  Injected,
  ValidationError,
  builtin,
  explain,
  explore,
  readDocument,
  run,
  statistics,
  type Exploration,
  type Run,
  type Scenario,
  type Trial,
} from "../src/index.js";
import { blockers, failed, missed } from "../src/exploration.js";
import type { JsonObject } from "../src/model.js";
import { readExplorationDocument } from "../src/reader.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "budgets.json"), "utf8")) as Json;
const BASE = JSON.parse(readFileSync(join(ROOT, VECTORS["base"] as string), "utf8")) as Json;

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(changes: Json): Json {
  const document = plain(BASE);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) delete document[key];
    else document[key] = plain({ value })["value"];
  }
  return document;
}

function execute(plan: Experiment, variant: string): Promise<Run> {
  const [scenario, operations] = builtin(plan.target, variant);
  return run(plan, scenario, { target: plan.target, operations, variant });
}

const cache = new Map<string, Promise<Run>>();
function vectorRun(name: string): Promise<Run> {
  let found = cache.get(name);
  if (found === undefined) {
    const c = (VECTORS["runs"] as Json[]).find((r) => r["name"] === name) as Json;
    found = execute(Experiment.parse(definition(c["changes"] as Json)), c["variant"] as string);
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
    if (change["remove"]) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: change["value"] })["value"];
    }
  }
  return document;
}

function experiment(name: string): Experiment {
  return Experiment.load(join(ROOT, "experiments", "budget", name));
}

describe("budgets.json", () => {
  for (const c of VECTORS["definitions"] as Json[]) {
    test(`definition ${c["name"] as string}`, () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      const checks = plan.definition()["checks"] as Json[];
      const expected = (c["canonical"] as Json)["checks"] as Json[];
      assert.deepEqual(checks, expected);
      // The canonical form orders a check's fields as the vector does.
      assert.deepEqual(checks.map((k) => Object.keys(k)), expected.map((k) => Object.keys(k)));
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
      await assert.rejects(execute(plan, "broken"), (error: unknown) => {
        assert.ok(error instanceof ValidationError);
        assert.match(error.message, /register/);
        return true;
      });
    });
  }

  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await vectorRun(c["name"] as string);
      const document = plain(result.document());
      assert.equal(result.verdict, c["verdict"]);
      assert.deepEqual(document["results"], c["results"]);
      const found = readDocument(plain(document));
      assert.equal(found.verdict, result.verdict);
      assert.deepEqual(plain(found.document()), document);
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = edit(plain((await vectorRun(c["run"] as string)).document()), c["edits"] as Json[]);
      assert.throws(() => readDocument(document), ValidationError, `accepted ${c["name"] as string}`);
    });
  }
});

test("a loop fails the budget instead of ending the run", async () => {
  // The exit test: the broken agent searches until the call cap stops it and
  // fails the calls check; the fixed one tries three times and hands off.
  const broken = await execute(experiment("search-down.json"), "broken");
  const fixed = await execute(experiment("search-down.json"), "fixed");
  assert.deepEqual([broken.verdict, fixed.verdict], ["violation", "passed"]);
  const treatment = broken.results.at(-1);
  assert.ok(treatment !== undefined);
  assert.deepEqual(
    [treatment.outcome, [...treatment.issues], treatment.metrics.size],
    ["Failed", ["check-1", "exhausted"], 0],
  );
  assert.equal(treatment.events.filter((e) => e.kind === "call").length, 64);
  const last = fixed.results.at(-1);
  assert.ok(last !== undefined);
  assert.equal(last.events.filter((e) => e.kind === "call").length, 3);
  assert.equal(last.events.at(-1)?.name, "handoff");
  // Negative control: the bound stated as a metric cannot see the loop, which
  // the cap aborts before any metric exists.
  const old = await execute(experiment("search-down-v1.json"), "broken");
  assert.equal(old.verdict, "incomplete");
  assert.deepEqual([old.results.at(-1)?.outcome, [...(old.results.at(-1)?.issues ?? [])]], ["Aborted", ["aborted"]]);
  assert.equal((await execute(experiment("search-down-v1.json"), "fixed")).verdict, "passed");
});

function search(name: string, variant: string, depth: number): Promise<Exploration> {
  const plan = experiment(name);
  const [scenario, operations] = builtin(plan.target, variant);
  return explore(plan, scenario, { target: plan.target, operations, variant, depth });
}

test("the search counts an exhausted treatment as failed", async () => {
  // The failure that lasts from the first search is a candidate (#76), and the
  // loop it causes is a finding.
  const broken = await search("search-down.json", "broken", 1);
  assert.equal(broken.verdict, "violation");
  const found = broken.candidates.filter((c) => c.verdict === "violation");
  assert.deepEqual(
    found.map((c) => [c.faults[0]?.kind, c.faults[0]?.limit]),
    [["fail", 256]],
  );
  const candidate = found[0];
  assert.ok(candidate !== undefined);
  assert.deepEqual([...(candidate.evidence.at(-1)?.issues ?? [])], ["check-1", "exhausted"]);
  assert.deepEqual([candidate.treatments.failed, candidate.treatments.missed], [1, 0]);
  // Readers take the finding back as the search recorded it.
  const recorded = plain(broken.document());
  assert.deepEqual(plain(readExplorationDocument(plain(recorded) as JsonObject).document()), recorded);
  assert.equal((await search("search-down.json", "fixed", 2)).verdict, "passed");
  // Negative control: one failure per call never makes the broken agent retry
  // more than three times within three faults.
  assert.equal((await search("search-down-v1.json", "broken", 3)).verdict, "passed");
});

test("statistics count an exhausted treatment as a failure", async () => {
  const stats = statistics(await vectorRun("broken"));
  assert.deepEqual([stats.evaluated, stats.failed], [2, 2]);
  // Negative control: the same loop stopped without a calls check is not
  // evaluable.
  assert.equal(statistics(await vectorRun("v1-broken")).evaluated, 0);
});

const CALLS = { kind: "calls", operation: "search", max: 3 };

/**
 * Searches until a search answers; with defect, a treatment first calls an
 * operation nobody registered, which latches a host defect.
 */
function looper(defect: boolean): Scenario {
  const answer = async (): Promise<string> => "results";
  return async (s) => {
    s.observe(new Fact("seen"));
    if (defect && s.treatment) {
      try {
        await s.read("nowhere", answer);
      } catch {
        // The host swallows its own defect; the latch keeps it.
      }
    }
    for (;;) {
      try {
        await s.read("search", answer);
        break;
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
      }
    }
    s.mark("handoff");
    return {};
  };
}

function looped(defect = false): Promise<Run> {
  const plan = Experiment.parse({ ...BASE, max_calls: 8, facts: [{ role: "seen" }], checks: [CALLS] });
  return run(plan, looper(defect), { target: "search", operations: { search: "read" } });
}

test("an exhausted arm keeps no facts", async () => {
  const result = await looped();
  const [control, treatment] = result.results;
  assert.ok(control !== undefined && treatment !== undefined);
  assert.deepEqual([treatment.outcome, [...treatment.issues]], ["Failed", ["check-1", "exhausted"]]);
  assert.deepEqual([treatment.facts.length, treatment.decisions.length], [0, 0]);
  // Negative control: the control reported the same fact and keeps it.
  assert.deepEqual(
    control.facts.map((f) => f.role),
    ["seen"],
  );
  const document = plain(result.document());
  assert.deepEqual(plain(readDocument(plain(document)).document()), document);
  // Readers refuse the fact the arm would have kept.
  const rows = document["results"] as Json[];
  (rows[1] as Json)["facts"] = (rows[0] as Json)["facts"];
  assert.throws(() => readDocument(document), /keeps no facts/);
});

test("a latched defect keeps the stopped arm aborted", async () => {
  // The loop breaks the calls check, but the host's defect makes the arm's
  // evidence untrustworthy, so the cap's stop ends the run as before.
  const result = await looped(true);
  assert.deepEqual(
    result.results.map((r) => [r.outcome, [...r.issues]]),
    [
      ["Passed", []],
      ["Aborted", ["aborted"]],
    ],
  );
  assert.equal(result.verdict, "incomplete");
});

test("the search credits an exhausted treatment only when every rule applied", async () => {
  const row = (await vectorRun("broken")).results[1];
  assert.ok(row !== undefined);
  assert.ok(failed(row, 1, new Set()));
  // A second rule that never applied leaves the failure unattributed.
  assert.ok(missed(row, 2));
  assert.ok(!failed(row, 2, new Set()));
  // A declared change was never confirmed, as after an unhandled signal.
  const changed = Experiment.parse({
    ...BASE,
    checks: [CALLS, { kind: "changed", metric: "a", reference: "b" }],
  });
  assert.ok(blockers(changed).has("exhausted"));
  assert.ok(!failed(row, 1, blockers(changed)));
});

test("the command line explains a broken budget", async () => {
  const record = await vectorRun("broken");
  assert.equal(
    explain(record.results[1] as Trial, record.design),
    "trial 1 treatment: Failed check-1 (calls search max 3, observed 8) exhausted",
  );
});
