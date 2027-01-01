/**
 * changes.html states what the command lines print (#72): the template's own functions, which the three runtimes
 * share, run on the changes.json of real comparisons.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

import {
  Boundary,
  Candidate,
  Event,
  Experiment,
  Exploration,
  Fault,
  Registered,
  Trial,
  builtin,
  compareSearches,
  explore,
  searchLines,
  type SearchComparison,
} from "../src/index.js";
import { pythonJson } from "../src/report.js";
import { ROOT } from "./support.js";

const template = readFileSync(new URL("../src/changes.html", import.meta.url), "utf8");
// The page's script up to where it starts drawing: its constants and functions.
const script = /<script>\r?\n"use strict";\r?\n([\s\S]*?)\r?\ndocument\.title = /.exec(template)?.[1];

interface Page {
  readonly lines: string[];
  readonly entries: [string, string][];
  readonly sections: string[];
}

/** What the page's functions return for one changes.json, as a browser would run them, copied out of its realm. */
function page(change: SearchComparison): Page {
  assert.ok(script, "changes.html has a script that ends before document.title");
  const text = pythonJson(change, "compact");
  const found = runInNewContext(
    `"use strict";\n${script}\nJSON.stringify({lines: lines(data), entries: entries(data), sections: SECTIONS.map((s) => s[0])});`,
    { document: { getElementById: (id: string) => (id === "perturb-data" ? { textContent: text } : {}) } },
  ) as string;
  return JSON.parse(found) as Page;
}

async function search(
  path: string,
  variant: string,
  options: { depth?: number; budget?: number; manifest?: Record<string, string> } = {},
): Promise<Exploration> {
  const plan = Experiment.load(join(ROOT, path));
  const [scenario, operations] = builtin(plan.target, variant);
  return explore(plan, scenario, { target: plan.target, operations, variant, depth: 2, ...options });
}

/** The search as a host that registered one more read would have written it. */
function registering(e: Exploration): Exploration {
  const stated = e.registered as Registered;
  return new Exploration(
    e.design,
    e.variant,
    e.depth,
    e.budget,
    e.control,
    e.candidates,
    e.complete,
    e.varied,
    e.boundary,
    e.baseline,
    new Registered(new Map([...stated.operations, ["audit", "read"]]), stated.kinds),
    e.manifest,
  );
}

function movedSearch(e: Exploration): Exploration {
  const source = e.candidates.find((c) => c.verdict === "violation");
  assert.ok(source && e.boundary);
  const baseline = e.boundary.baseline.map((row) => {
    const events = [...row.events];
    const at = events.findIndex((event) => event.kind === "call" && event.name === "issue_refund");
    assert.notEqual(at, -1);
    const original = events[at] as Event;
    events.splice(at, 0, new Event(original.seq, "call", original.name, original.agent));
    return new Trial(row.trial, row.arm, row.outcome, row.issues, row.metrics, events, row.error, row.facts, row.decisions);
  });
  const boundary = new Boundary(
    baseline,
    e.boundary.extended,
    e.boundary.calls,
    e.boundary.eligible,
    e.boundary.attempted,
    e.boundary.passed,
    e.boundary.violation,
    e.boundary.incomplete,
    e.boundary.ineffective,
    e.boundary.exposed,
    e.boundary.incompatible,
    e.boundary.superset,
    e.boundary.varied,
    e.boundary.budget,
    e.boundary.stopped,
    e.boundary.size,
    e.boundary.alone,
    e.boundary.combined,
  );
  const candidate = new Candidate(
    [new Fault("issue_refund", "response_loss", "agent", null, 2)],
    "violation",
    [...source.issues],
    source.evidence,
    source.treatments,
    source.exposures,
    source.exposed,
  );
  return new Exploration(
    e.design,
    e.variant,
    e.depth,
    e.budget,
    e.control,
    [candidate],
    e.complete,
    e.varied,
    boundary,
    e.baseline,
    e.registered,
    e.manifest,
  );
}

test("the page states each comparison as the command lines print it", async () => {
  const gate = "experiments/explore/refund-gate.json";
  const fixed = await search(gate, "fixed");
  const broken = await search(gate, "broken");
  const moved = compareSearches(broken, movedSearch(broken));
  const comparisons = [
    compareSearches(fixed, broken),
    compareSearches(broken, fixed),
    compareSearches(broken, broken),
    compareSearches(broken, await search(gate, "broken", { budget: 2 })),
    compareSearches(await search(gate, "fixed", { budget: 2 }), broken),
    compareSearches(
      await search("experiments/compare/canary.json", "broken"),
      await search("experiments/compare/canary.json", "fixed"),
    ),
    compareSearches(
      await search("experiments/attempts/inflight.json", "broken"),
      await search("experiments/attempts/inflight.json", "fixed"),
    ),
    compareSearches(
      await search("experiments/compare/canary-rollout.json", "broken"),
      await search("experiments/compare/canary-rollout.json", "fixed"),
    ),
    compareSearches(
      fixed,
      registering(await search(gate, "fixed", { manifest: { "app.version": "2" } })),
    ),
    moved,
  ];
  const [regressed, repaired] = comparisons as [SearchComparison, SearchComparison];
  const covered = new Set<string>();
  for (const change of comparisons) {
    const view = page(change);
    assert.deepEqual(view.lines, searchLines(change));
    for (const [section] of view.entries) {
      assert.ok(view.sections.includes(section), section);
      covered.add(section);
    }
  }
  // Every section the page draws holds a line of some comparison here, so no branch of the page goes untested.
  assert.deepEqual([...covered].sort(), [...page(regressed).sections].sort());
  // Negative control: two comparisons that differ print different lines, and the page follows each.
  assert.notDeepEqual(page(regressed).lines, page(repaired).lines);
});
