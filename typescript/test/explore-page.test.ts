/**
 * explore.html states every check and only what the search placed (#63): the template's own functions, which the
 * three runtimes share, run on the explore.json of real searches.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

import { Experiment, Fact, Injected, builtin, explore, type Session } from "../src/index.js";
import { pythonJson } from "../src/report.js";
import { ROOT } from "./support.js";

const template = readFileSync(new URL("../src/explore.html", import.meta.url), "utf8");
// The page's script up to where it starts drawing: its constants and functions.
const script = /<script>\r?\n"use strict";\r?\n([\s\S]*?)\r?\ndocument\.title = /.exec(template)?.[1];

type Json = Record<string, unknown>;
type Row = Json & { readonly arm: string; readonly issues: string[]; readonly metrics: Json; readonly events: Json[] };
type Candidate = Json & { readonly faults: Json[]; readonly evidence: Row[] };
type Document = Json & { readonly design: Json & { readonly checks: Json[] }; readonly candidates: Candidate[] };

interface Page {
  describe(check: Json, metrics?: Json): string;
  decided(check: Json, index: number, row: Json): string;
  explain(code: string, c: Json, metrics?: Json, row?: Json): string;
  searched(): string[];
  eventLabel(event: Json): string;
  moment(event: Json): string;
  runnable(c: Json): boolean;
  boundaryText(b: Json): string;
}

/** The page's functions over one explore.json, as a browser would run them; what they return is copied out of the
 * page's realm, whose arrays deepEqual would not take for this one's. */
function page(document: Json): Page {
  assert.ok(script, "explore.html has a script that ends before document.title");
  const text = pythonJson(document, "compact");
  const functions = runInNewContext(
    `"use strict";\n${script}\n({describe, decided, explain, searched, eventLabel, moment, runnable, boundaryText});`,
    { document: { getElementById: (id: string) => (id === "perturb-data" ? { textContent: text } : {}) } },
  ) as Record<string, (...args: unknown[]) => unknown>;
  return Object.fromEntries(
    Object.entries(functions).map(([name, f]) => [
      name,
      (...args: unknown[]) => JSON.parse(JSON.stringify(f(...args) ?? null)) as unknown,
    ]),
  ) as unknown as Page;
}

async function search(path: string, variant: string, depth = 1, alone: string[] = []): Promise<Document> {
  const plan = Experiment.load(join(ROOT, path));
  const [scenario, operations] = builtin(plan.target, variant);
  const found = await explore(plan, scenario, { target: plan.target, operations, variant, depth, alone });
  return JSON.parse(pythonJson(found.document(), "compact")) as Document;
}

/** A search's own design with no candidate, for the functions that read only the definition. */
function bare(plan: Experiment): Json {
  const design = JSON.parse(pythonJson(plan.definition(), "compact")) as Json;
  return { design, candidates: [], findings: [], varied: [], target: plan.target, variant: "broken" };
}

test("each check kind is stated by its own fields", () => {
  const plan = Experiment.load(join(ROOT, "experiments/profiles/refund-stale.json"));
  const view = page(bare(plan));
  const checks: [Json, string][] = [
    [{ kind: "min", metric: "refunds", limit: 1 }, "min refunds 1"],
    [{ kind: "agrees", metric: "paid", reference: "ledger" }, "agrees paid, reference ledger"],
    [{ kind: "evaluator", name: "tone" }, "evaluator tone"],
    [{ kind: "attested", name: "agrees" }, "refund.v1 agrees"],
    [{ kind: "require", event: "replied" }, "require replied"],
    [{ kind: "before", event: "paid", prior: "approved", reset: "voided" }, "approved before paid, reset by voided"],
    [{ kind: "within", event: "failed", then: "handoff", steps: 2 }, "handoff within 2 steps of failed"],
    [
      { kind: "committed", operation: "refund", metric: "credited" },
      "committed: credited is the refund call that committed, or 0 if none did",
    ],
    [{ kind: "count", role: "hold", max: 1 }, "count hold max 1"],
    [{ kind: "permits", grant: ["grant"], consume: ["use"] }, "permits use by grant"],
  ];
  assert.deepEqual(
    checks.map(([check]) => view.describe(check)),
    checks.map(([, text]) => text),
  );
  // A profile's attested checks are decided in check order, one decision each.
  const row = { facts: [], decisions: ["first", "second"].map((reason) => ({ reason, fact: 0, reference: 0 })) };
  const [, agrees] = (bare(plan)["design"] as Json)["checks"] as Json[];
  assert.equal(view.decided(agrees as Json, 1, row), ": second");
});

test("inflight.json: the committed check and every issue are explained", async () => {
  const data = await search("experiments/attempts/inflight.json", "broken");
  const view = page(data);
  assert.deepEqual(
    data.design.checks.map((check) => view.describe(check)),
    [
      "min refunds 1",
      "max refunds 1",
      "require replied",
      "committed: credited is the refund call that committed, or 0 if none did",
    ],
  );
  const shown = data.candidates.flatMap((c) =>
    c.evidence.flatMap((row) => row.issues.map((code) => view.explain(code, c, row.metrics, row))),
  );
  assert.ok(shown.some((text) => text.startsWith("Violation: check-4 (committed: credited=")), shown.join("\n"));
  for (const text of shown) assert.doesNotMatch(text, /undefined/);
  const deferred = { faults: [{ kind: "defer", operation: "refund", agent: "agent", invocation: 2 }] };
  assert.equal(
    view.explain("unexposed-1", deferred),
    "Rule unexposed: unexposed-1 (defer on refund by agent fired, but none of its injections applied)",
  );
  assert.equal(view.explain("miss-1", deferred), "Rule missed: miss-1 (defer on refund by agent never fired)");
});

test("reconcile.json: the outage is placed from each call into its domain, and times are shown", async () => {
  const data = await search("experiments/domains/reconcile.json", "broken");
  const view = page(data);
  const placed = view.searched();
  assert.ok(placed.includes("outage of payments for 30,000 ms: from each call into payments"), placed.join("\n"));
  for (const text of placed) assert.doesNotMatch(text, /undefined/);
  // #76: the control calls issue_refund and then notify; only the first is in payments.
  const outages = data.candidates.flatMap((c) => c.faults.filter((f) => f["kind"] === "outage"));
  assert.deepEqual(outages, [{ kind: "outage", domain: "payments", start: 1, limit: 256, ms: 30000 }]);
  // A definition with failure domains runs every arm on a virtual clock.
  const events = data.candidates.flatMap((c) => c.evidence.flatMap((row) => row.events));
  assert.ok(events.length > 0 && events.every((event) => typeof event["time"] === "number"));
  assert.equal(view.moment({ kind: "call", time: 3000 }), " · at 3,000 ms");
  assert.equal(view.moment({ kind: "call" }), "");
  assert.equal(view.eventLabel({ kind: "outage", rule: 2 }), "Outage #2");
  assert.equal(view.eventLabel({ kind: "release", rule: 2 }), "Release #2");
  // reconcile is a built-in target, so the command line reproduces its findings.
  assert.equal(view.runnable(data.candidates[0] as Json), true);
});

test("a decision is cited only for the check it decides", async () => {
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v3",
    sampling: "scripted",
    name: "mixed",
    target: "probe",
    hypothesis: "A failed notice is not lost.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "tell", kind: "fail" }],
    facts: [{ role: "hold" }],
    checks: [
      { kind: "max", metric: "lost", limit: 0 },
      { kind: "count", role: "hold", max: 1 },
    ],
  });
  const scenario = async (s: Session) => {
    let lost = 0;
    try {
      await s.call("tell", async () => "ok");
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      lost = 1;
    }
    s.observe(new Fact("hold"));
    return { lost };
  };
  const found = await explore(plan, scenario, { target: "probe", operations: { tell: "call" } });
  const data = JSON.parse(pythonJson(found.document(), "compact")) as Document & { findings: number[] };
  const view = page(data);
  const c = data.candidates[(data.findings[0] as number) - 1] as Candidate;
  const row = c.evidence.find((r) => r.arm === "treatment") as Row;
  assert.deepEqual([row.issues, (row["decisions"] as Json[]).length], [["check-1"], 1]);
  assert.equal(view.explain("check-1", c, row.metrics, row), "Violation: check-1 (max lost 0, observed 1)");
  assert.match(view.decided(data.design.checks[1] as Json, 1, row), /^: /);
});

test("the boundary distinguishes partial proposal counts from complete coverage", async () => {
  const plan = Experiment.load(join(ROOT, "experiments/explore/refund-gate.json"));
  const [scenario, operations] = builtin(plan.target, "fixed");
  const found = await explore(plan, scenario, { target: plan.target, operations, depth: 1, work: 4 });
  const data = found.document();
  assert.match(page(data).boundaryText(data["boundary"] as Json),
    /^Proposal budget reached after 4 proposals\. Counts cover only the proposals examined\. Ran 2 of 2/);
});

test("the boundary names the operations tried alone and the sets they left out", async () => {
  // #72: only a search that tried some faults alone says so.
  const alone = await search("experiments/stock/hold.json", "fixed", 2, ["stock"]);
  const text = page(alone).boundaryText(alone["boundary"] as Json);
  assert.ok(
    text.endsWith(
      "Not eligible: 7 placements where the effect cannot act, 0 calls only some trials made, " +
        "12 sets that would add a fault on stock, tried only by itself, to another.",
    ),
    text,
  );
  assert.ok(text.startsWith("Ran 22 of 22 eligible fault sets,"), text);
  const every = await search("experiments/stock/hold.json", "fixed", 2);
  const plain = page(every).boundaryText(every["boundary"] as Json);
  assert.ok(plain.endsWith("0 calls only some trials made."), plain);
  assert.doesNotMatch(plain, /tried only by itself/);
});
