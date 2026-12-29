/**
 * Comparing the findings of two explorations of one definition
 * (python/tests/test_compare_search.py, ADR 0039).
 */

import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  builtin,
  compareSearches,
  explore,
  readExploration,
  reportExploration,
  reportSearchComparison,
  searchLines,
  type Exploration,
} from "../src/index.js";
import { ROOT } from "./support.js";

const GATE = join(ROOT, "experiments/explore/refund-gate.json");
const LOST = { operation: "issue_refund", kind: "response_loss", agent: "agent", invocation: 1 };

function plan(edit: (definition: Record<string, unknown>) => void = () => {}): Experiment {
  const definition = JSON.parse(readFileSync(GATE, "utf8")) as Record<string, unknown>;
  edit(definition);
  return Experiment.parse(definition);
}

function search(variant: string, budget = 256, design: Experiment = plan()): Promise<Exploration> {
  const [scenario, operations] = builtin(design.target, variant);
  return explore(design, scenario, { target: design.target, operations, variant, budget });
}

function verified(exploration: Exploration, directory: string): Exploration {
  reportExploration(exploration, directory);
  return readExploration(join(directory, "explore.json"));
}

function scratch(): string {
  return mkdtempSync(join(tmpdir(), "perturb-changes-"));
}

test("a new finding fails and a fixed one passes", async () => {
  const fixed = await search("fixed");
  const broken = await search("broken");
  assert.deepEqual([fixed.verdict, broken.verdict], ["passed", "violation"]);
  const directory = scratch();
  try {
    // One side as written and verified, the other in memory: the redacted hypothesis still matches.
    const regressed = compareSearches(fixed, verified(broken, join(directory, "broken")));
    assert.equal(regressed.verdict, "violation");
    assert.deepEqual(regressed.new, [
      { finding: 1, faults: [LOST], issues: ["check-1"], before: "passed", after: "violation" },
    ]);
    assert.deepEqual([regressed.persisting, regressed.fixed], [[], []]);
    const improved = compareSearches(broken, verified(fixed, join(directory, "fixed")));
    assert.equal(improved.verdict, "passed");
    assert.deepEqual(improved.new, []);
    assert.deepEqual(
      improved.fixed.map((c) => [c.faults, c.before, c.after]),
      [[[LOST], "violation", "passed"]],
    );
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a known finding does not fail the comparison", async () => {
  const broken = await search("broken");
  const known = compareSearches(broken, broken);
  assert.deepEqual([known.verdict, known.new, known.fixed], ["passed", [], []]);
  assert.deepEqual(
    known.persisting.map((c) => c.faults),
    [[LOST]],
  );
  // The later search still fails on its own.
  assert.equal(known.after.verdict, "violation");
});

test("a finding the earlier search never ran is new", async () => {
  // A budget of 2 stops the earlier search before the lost reply.
  const early = await search("fixed", 2);
  assert.equal(early.complete, false);
  const change = compareSearches(early, await search("broken"));
  assert.equal(change.verdict, "violation");
  assert.deepEqual(
    change.new.map((c) => c.before),
    ["not run"],
  );
});

test("a cut later search cannot vouch for what it did not run", async () => {
  const change = compareSearches(await search("broken"), await search("broken", 2));
  assert.equal(change.verdict, "incomplete");
  assert.deepEqual([change.new, change.persisting], [[], []]);
  assert.deepEqual(
    change.unresolved.map((c) => [c.faults, c.after]),
    [[[LOST], "not run"]],
  );
  assert.deepEqual(change.reasons, ["the budget or a stop ended the later search"]);
  // Negative control: the same search with the budget it needs is complete.
  assert.deepEqual(compareSearches(await search("broken"), await search("fixed")).reasons, []);
});

test("a later control that fails fails the comparison", async () => {
  const strict = plan((d) => {
    d["checks"] = [{ kind: "max", metric: "refunds", limit: 0 }];
  });
  const failing = await search("fixed", 256, strict);
  assert.deepEqual([failing.control, failing.candidates.length], ["violation", 0]);
  const change = compareSearches(failing, failing);
  assert.equal(change.verdict, "violation");
  assert.deepEqual(change.reasons, ["the later control is violation: the control must pass to explore"]);
});

test("searches of different definitions are refused", async () => {
  const seeded = await search(
    "fixed",
    256,
    plan((d) => {
      d["seed"] = 43;
    }),
  );
  const plain = await search("fixed");
  assert.throws(() => compareSearches(plain, seeded), /same executable experiment definition/);
});

test("the report fails a new finding in JUnit and never mixes folders", async () => {
  const fixed = await search("fixed");
  const broken = await search("broken");
  const directory = scratch();
  try {
    const changes = join(directory, "changes");
    const change = reportSearchComparison(fixed, broken, changes);
    const written = JSON.parse(readFileSync(join(changes, "changes.json"), "utf8")) as unknown;
    assert.deepEqual(written, JSON.parse(JSON.stringify(change)));
    const xml = readFileSync(join(changes, "changes.xml"), "utf8");
    assert.match(xml, /<testsuite name="refund-gate" tests="2" failures="1" errors="0" skipped="0">/);
    assert.match(
      xml,
      /<testcase classname="refund" name="response_loss on issue_refund #1 by agent"><failure message="new">/,
    );
    assert.deepEqual(searchLines(change).slice(1), [
      "  new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1",
    ]);
    const searched = join(directory, "search");
    reportExploration(broken, searched);
    assert.throws(() => reportSearchComparison(fixed, broken, searched), /holds explore\.json/);
    // Another kind of output in a reused folder removes the stale comparison.
    reportExploration(broken, changes);
    assert.equal(existsSync(join(changes, "changes.json")), false);
    assert.equal(existsSync(join(changes, "changes.xml")), false);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
