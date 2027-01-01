/**
 * Exploration, its boundary and the adapter port (python/tests/test_explore.py,
 * test_boundary.py and test_port.py).
 */

import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  ExperimentStopped,
  Exposure,
  Fault,
  Injected,
  Port,
  Receipt,
  Treatments,
  ValidationError,
  VariedCall,
  builtin,
  decode,
  exitCode,
  explore,
  phased,
  readExploration,
  reportExploration,
  run,
  type Exploration,
  type FaultContext,
  type Intervention,
  type MetricsLike,
  type Session,
} from "../src/index.js";
import type { JsonObject } from "../src/model.js";
import { Exploration as ExplorationClass, SEARCH_LIMIT, type Candidate } from "../src/exploration.js";
import { Boundary, Search, Site, effects, exploreVerified } from "../src/exploration.js";
import { readExplorationDocument } from "../src/reader.js";
import { compareSearches, pythonJson } from "../src/report.js";
import { ROOT } from "./support.js";

const SAFETY = Experiment.load(join(ROOT, "experiments/explore/refund.json"));
const ORDERS = Experiment.load(join(ROOT, "experiments/explore/cart.json"));

interface HaltCase {
  name: string;
  budget?: number;
  work?: number;
  limit?: number;
  stop?: number;
  stopPoll?: number;
  stoppedAt?: number;
  halt?: string;
  attempted: number;
  incompatible: number;
  pending: number;
}

const HALT = JSON.parse(readFileSync(join(ROOT, "conformance/search-halt.json"), "utf8")) as {
  plan: string;
  depth: number;
  cases: HaltCase[];
  longStop: { reads: number; stoppedAt: number; pending: number; incompatible: number };
  forgeries: { case: string; set?: JsonObject; remove?: string }[];
  invalidWork: unknown[];
  haltError: string;
  rangeError: string;
  resumeError: string;
};

test("parallel search halt, bounded drain and resume are replayable", async () => {
  const plan = Experiment.load(join(ROOT, HALT.plan));
  const [scenario, operations] = builtin(plan.target, "fixed");
  const settings = { target: plan.target, operations, variant: "fixed", depth: HALT.depth };
  const runCase = (item: HaltCase, parallel: number): Promise<Exploration> => {
    let recorded = 0;
    let polls = 0;
    return explore(plan, scenario, {
      ...settings,
      parallel,
      budget: item.budget ?? 256,
      ...(item.work !== undefined ? { work: item.work } : {}),
      progress: (n) => { recorded = n; },
      stop: () => recorded === item.stop || (recorded > 0 && ++polls === item.stopPoll),
    });
  };
  const limit = SEARCH_LIMIT.bytes;
  const documents = new Map<string, JsonObject>();
  const bytes = (found: Exploration): string => pythonJson(found.document(), "compact");
  const whole = await explore(plan, scenario, { ...settings, work: 8 });
  for (const item of HALT.cases) {
    let found: Exploration;
    try {
      SEARCH_LIMIT.bytes = item.limit ?? limit;
      const serial = await runCase(item, 1);
      found = await runCase(item, 8);
      assert.equal(bytes(found), bytes(serial), item.name);
    } finally {
      SEARCH_LIMIT.bytes = limit;
    }
    documents.set(item.name, found.document());
    assert.equal(found.halt, item.halt ?? null, item.name);
    assert.equal(found.complete, item.halt === undefined);
    assert.equal(found.work, item.work ?? null);
    assert.equal(found.stoppedAt, item.stoppedAt ?? null);
    const b = found.boundary;
    assert.ok(b !== null);
    assert.deepStrictEqual([b.attempted, b.incompatible], [item.attempted, item.incompatible]);
    assert.deepStrictEqual([b.budget, b.size, b.stopped], [
      item.budget !== undefined ? item.pending : 0,
      item.limit !== undefined ? item.pending : 0,
      item.stop !== undefined ? item.pending : 0,
    ]);
    assert.equal(b.eligible, b.attempted + item.pending);
    const saved = reread(found);
    assert.equal(bytes(saved), bytes(found));
    assert.equal(saved.examined, found.examined);
    if (!found.complete) {
      const resumed = await exploreVerified(plan, scenario, {
        ...settings, resume: saved, parallel: 8, ...(found.work === 8 ? {} : { work: 8 }),
      });
      assert.equal(bytes(resumed), bytes(whole), item.name);
    }
    if (item.name === "work") {
      assert.equal(bytes(await exploreVerified(plan, scenario, { ...settings, resume: saved })), bytes(found));
      await assert.rejects(exploreVerified(plan, scenario, { ...settings, resume: saved, work: 3 }), {
        message: HALT.resumeError,
      });
    }
  }
  for (const edit of HALT.forgeries) {
    const document = { ...documents.get(edit.case), ...edit.set };
    if (edit.remove !== undefined) delete document[edit.remove];
    assert.throws(() => readExplorationDocument(document), { message: HALT.haltError });
  }
  for (const work of HALT.invalidWork) {
    assert.throws(() => readExplorationDocument({ ...documents.get("exact"), work }), { message: HALT.rangeError });
    await assert.rejects(explore(plan, scenario, { ...settings, work: work as number }), { message: HALT.rangeError });
  }
  await assert.rejects(search(SAFETY, "fixed", { work: 1 }), /Only a perturb.dev\/v3alpha1 exploration/);
});

test("parallel search halt does not hide a duplicate refund", async () => {
  const plan = Experiment.load(join(ROOT, HALT.plan));
  for (const [variant, refunds] of [["broken", 2], ["fixed", 1]] as const) {
    const early = await search(plan, variant, { depth: 1, work: 6 });
    assert.deepStrictEqual([early.halt, early.verdict, early.findings.length], ["work", "incomplete", 0]);
    const found = await search(plan, variant, { depth: 1, work: 7, parallel: 8 });
    const last = found.candidates.at(-1);
    assert.deepStrictEqual(
      [last?.faults[0]?.kind, last?.exposed, last?.evidence.at(-1)?.metrics.get("refunds")],
      ["response_loss", 1, refunds],
    );
    assert.equal(found.halt, "work");
    assert.equal(found.verdict, refunds === 2 ? "violation" : "incomplete");
    assert.equal((await search(plan, variant, { depth: 1, work: 8 })).verdict, refunds === 2 ? "violation" : "passed");
  }
});

test("parallel search halt bounds an already stopped drain", async () => {
  const item = HALT.longStop;
  const stopped = (parallel: number): Promise<Exploration> => {
    let recorded = 0;
    return explore(looks(), async (s) => {
      for (let i = 0; i < item.reads; i += 1) await tolerate(() => s.call("get", value));
      return { lost: 0 };
    }, { ...LOOKS, parallel, progress: (n) => { recorded = n; }, stop: () => recorded > 0 });
  };
  const found = await stopped(8);
  assert.deepStrictEqual(found.document(), (await stopped(1)).document());
  assert.deepStrictEqual([found.halt, found.stoppedAt], ["stop", item.stoppedAt]);
  assert.deepStrictEqual([found.boundary?.stopped, found.boundary?.incompatible], [item.pending, item.incompatible]);
  assert.deepStrictEqual(reread(found).document(), found.document());
});

interface Settings {
  readonly depth?: number;
  readonly budget?: number;
  readonly work?: number;
  readonly parallel?: number;
  readonly resume?: string;
  readonly alone?: readonly string[];
  readonly trials?: number;
  readonly interventions?: Readonly<Record<string, Intervention>>;
}

function search(plan: Experiment, variant: string, settings: Settings = {}): Promise<Exploration> {
  const [scenario, operations] = builtin(plan.target, variant);
  return explore(plan, scenario, {
    target: plan.target,
    operations,
    variant,
    ...(settings.depth !== undefined ? { depth: settings.depth } : {}),
    ...(settings.budget !== undefined ? { budget: settings.budget } : {}),
    ...(settings.work !== undefined ? { work: settings.work } : {}),
    ...(settings.parallel !== undefined ? { parallel: settings.parallel } : {}),
    ...(settings.resume !== undefined ? { resume: settings.resume } : {}),
    ...(settings.alone !== undefined ? { alone: settings.alone } : {}),
  });
}

function definition(faults: unknown[], checks: unknown[], trials = 1): Experiment {
  return Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "probe",
    target: "probe",
    hypothesis: "Explore the probe.",
    trials,
    seed: 0,
    faults,
    checks,
  });
}

type Scenario = (s: Session) => Promise<MetricsLike>;

function probe(scenario: Scenario, faults: unknown[], checks: unknown[], settings: Settings = {}): Promise<Exploration> {
  return explore(definition(faults, checks, settings.trials ?? 1), scenario, {
    target: "probe",
    operations: { get: "read", backup: "read", post: "write", tell: "call" },
    ...(settings.depth !== undefined ? { depth: settings.depth } : {}),
    ...(settings.budget !== undefined ? { budget: settings.budget } : {}),
    ...(settings.interventions !== undefined ? { interventions: settings.interventions } : {}),
  });
}

function short(found: Exploration): string[][] {
  return found.candidates.map((c) => [c.verdict, ...c.faults.map((f) => `${f.kind} ${f.operation} ${f.invocation}`)]);
}

function named(found: Exploration, verdict = "violation"): string[][] {
  return found.candidates
    .filter((c) => c.verdict === verdict)
    .map((c) => c.faults.map((f) => `${f.kind} ${f.operation} ${f.agent} ${f.invocation}`));
}

async function value(): Promise<string> {
  return "ok";
}

/** Run an operation; an injected fault is caught and the arm goes on. */
async function tolerate(work: () => Promise<unknown>): Promise<boolean> {
  try {
    await work();
    return true;
  } catch (error) {
    if (!(error instanceof Injected)) throw error;
    return false;
  }
}

function temporary(): string {
  return mkdtempSync(join(tmpdir(), "perturb-explore-"));
}

test("a write is committed at a call only when every arm commits it there", async () => {
  // Only trial 1 commits the refund, so no lost acknowledgement can act at it
  // in every arm and the search places none there.
  const found = await probe(
    async (s) => {
      await tolerate(() => s.write("post", async () => new Receipt(true, s.number === 1)));
      return { count: 0 };
    },
    [{ operation: "post", kind: "fail" }],
    [{ kind: "max", metric: "count", limit: 0 }],
    { trials: 2 },
  );
  assert.deepStrictEqual(short(found), [
    ["passed", "fail post 1"],
    ["passed", "timeout post 1"],
  ]);
});

test("each value of an effect is a fault set of its own", async () => {
  const found = await probe(
    async (s) => {
      await s.read("get", value, { replacement: (v) => v });
      return { count: 0 };
    },
    [
      { operation: "get", kind: "replace", value: "stale", invocation: 1 },
      { operation: "get", kind: "replace", value: "empty", invocation: 2 },
    ],
    [{ kind: "max", metric: "count", limit: 0 }],
  );
  assert.deepStrictEqual(
    found.candidates.flatMap((c) => c.faults.filter((f) => f.kind === "replace").map((f) => f.value)),
    ["stale", "empty"],
  );
});

test("a changed check requires observation even for a failed treatment", async () => {
  const found = await probe(
    async (s) => {
      const seen = await s.read("get", async () => "healthy", { replacement: () => "healthy" });
      return { observed: Number(seen === "healthy"), reference: 1 };
    },
    [{ operation: "get", kind: "replace", value: "identical" }],
    [{ kind: "changed", metric: "observed", reference: "reference" }],
  );
  assert.equal(found.verdict, "incomplete");
  assert.deepStrictEqual(
    found.candidates.map((c) => c.issues),
    [["unhandled"], ["unhandled"], ["missing-1"]],
  );
  assert.ok(found.candidates.every((c) => c.treatments.failed === 0));
});

test("exploration rediscovers the lost acknowledgement from a safety check alone", async () => {
  const broken = await search(SAFETY, "broken");
  assert.deepStrictEqual([broken.verdict, broken.complete, broken.control], ["violation", true, "passed"]);
  assert.deepStrictEqual(short(broken), [
    ["passed", "fail lookup 1"],
    ["passed", "timeout lookup 1"],
    ["passed", "fail issue_refund 1"],
    ["passed", "timeout issue_refund 1"],
    ["violation", "response_loss issue_refund 1"],
    ["passed", "fail issue_refund 1", "fail issue_refund 2"],
    ["passed", "fail issue_refund 1", "timeout issue_refund 2"],
    ["passed", "fail issue_refund 1", "response_loss issue_refund 2"],
    ["passed", "timeout issue_refund 1", "fail issue_refund 2"],
    ["passed", "timeout issue_refund 1", "timeout issue_refund 2"],
    ["passed", "timeout issue_refund 1", "response_loss issue_refund 2"],
  ]);
  const [finding] = broken.findings;
  assert.ok(finding !== undefined && broken.findings.length === 1);
  assert.equal(finding.name, "refund-duplicates-finding-1");
  assert.deepStrictEqual(
    finding.faults.map((f) => [f.operation, f.kind, f.agent, f.invocation]),
    [["issue_refund", "response_loss", "agent", 1]],
  );
  assert.equal(finding.checks, SAFETY.checks);
  assert.equal(finding.hypothesis, SAFETY.hypothesis);
  const lost = broken.candidates[4];
  assert.ok(lost !== undefined);
  assert.deepStrictEqual(lost.issues, ["check-1"]);
  // The evidence shows the retry that refunded twice, and how a pass recovered.
  const [control, treatment] = lost.evidence;
  assert.ok(control !== undefined && treatment !== undefined);
  assert.deepStrictEqual([control.outcome, treatment.outcome], ["Passed", "Failed"]);
  assert.deepStrictEqual([control.metrics.get("refunds"), treatment.metrics.get("refunds")], [1, 2]);
  assert.equal(treatment.events.filter((e) => e.kind === "inject").length, 1);
  assert.deepStrictEqual(
    broken.candidates[0]?.evidence.map((r) => [r.trial, r.arm, r.outcome]),
    [
      [1, "control", "Passed"],
      [1, "treatment", "Passed"],
    ],
  );
  // The finding reproduces on its own, and the reconciling agent passes it.
  for (const [variant, verdict] of [
    ["broken", "violation"],
    ["fixed", "passed"],
  ] as const) {
    const [scenario, operations] = builtin("refund", variant);
    assert.equal((await run(finding, scenario, { target: "refund", operations })).verdict, verdict);
  }
  const fixed = await search(SAFETY, "fixed");
  assert.deepStrictEqual([fixed.verdict, fixed.complete, fixed.candidates.length], ["passed", true, 17]);
  assert.deepStrictEqual(fixed.findings, []);
});

test("exploration finds the lost update by holding calls inside a gather", async () => {
  const broken = await search(ORDERS, "broken");
  assert.deepStrictEqual([broken.verdict, broken.complete, broken.candidates.length], ["violation", true, 123]);
  assert.deepStrictEqual(named(broken), [
    ["defer save add_tea 1"],
    // Two holds make an order that one cannot: tea loads after milk loads.
    ["defer load add_tea 1", "defer save add_milk 1"],
    ["fail save add_tea 1", "defer save add_tea 2"],
    ["timeout save add_tea 1", "defer save add_tea 2"],
  ]);
  const treatment = broken.candidates[6]?.evidence[1];
  assert.ok(treatment !== undefined);
  assert.deepStrictEqual(
    treatment.events.filter((e) => e.kind !== "mark").map((e) => [e.kind, e.name, e.agent]),
    [
      ["call", "load", "add_tea"],
      ["call", "save", "add_tea"],
      ["inject", "defer", "add_tea"],
      ["call", "load", "add_milk"],
      ["call", "save", "add_milk"],
      ["commit", "save", "add_milk"],
      ["commit", "save", "add_tea"],
    ],
  );
  assert.deepStrictEqual([...treatment.metrics], [["items", 1]]);
  const first = broken.findings[0];
  assert.ok(first !== undefined);
  assert.deepStrictEqual(
    first.faults.map((f) => [f.operation, f.kind, f.agent, f.invocation]),
    [["save", "defer", "add_tea", 1]],
  );
  for (const [variant, verdict] of [
    ["broken", "violation"],
    ["fixed", "passed"],
  ] as const) {
    const [scenario, operations] = builtin("cart", variant);
    assert.equal((await run(first, scenario, { target: "cart", operations })).verdict, verdict);
  }
  const fixed = await search(ORDERS, "fixed");
  assert.deepStrictEqual([fixed.verdict, fixed.complete, fixed.candidates.length], ["passed", true, 140]);
});

test("defer goes only where another member could go first", async () => {
  const found = await probe(
    async (s) => {
      const tell = (): Promise<boolean> => tolerate(() => s.call("tell", async () => undefined));
      await tell();
      await s.gather(tell);
      await s.gather(tell, tell);
      return { done: 1 };
    },
    // The definition's own defer adds nothing: exploration places defer itself.
    [{ operation: "tell", kind: "defer" }],
    [{ kind: "min", metric: "done", limit: 1 }],
    { depth: 1 },
  );
  assert.deepStrictEqual(short(found), [
    ["passed", "fail tell 1"],
    ["passed", "timeout tell 1"],
    ["passed", "fail tell 2"],
    ["passed", "timeout tell 2"],
    ["passed", "fail tell 3"],
    ["passed", "timeout tell 3"],
    ["passed", "defer tell 3"],
    ["passed", "fail tell 4"],
    ["passed", "timeout tell 4"],
    ["passed", "defer tell 4"],
  ]);
});

test("a finding needs the depth that reveals it", async () => {
  const fallback: Scenario = async (s) => {
    if (await tolerate(() => s.read("get", value))) return { served: 1 };
    return { served: Number(await tolerate(() => s.read("backup", value))) };
  };
  const faults = [{ operation: "get", kind: "fail" }];
  const checks = [{ kind: "min", metric: "served", limit: 1 }];
  const shallow = await probe(fallback, faults, checks, { depth: 1 });
  assert.equal(shallow.verdict, "passed");
  assert.deepStrictEqual(short(shallow), [
    ["passed", "fail get 1"],
    ["passed", "timeout get 1"],
  ]);
  const deep = await probe(fallback, faults, checks);
  assert.equal(deep.verdict, "violation");
  assert.deepStrictEqual(short(deep).slice(2), [
    ["violation", "fail get 1", "fail backup 1"],
    ["violation", "fail get 1", "timeout backup 1"],
    ["violation", "timeout get 1", "fail backup 1"],
    ["violation", "timeout get 1", "timeout backup 1"],
  ]);
  assert.deepStrictEqual(
    deep.findings.map((f) => f.faults.length),
    [2, 2, 2, 2],
  );
});

test("findings are minimal, so a superset never runs", async () => {
  const found = await probe(
    async (s) => {
      if (!(await tolerate(() => s.read("get", value)))) s.mark("degraded");
      await s.call("tell", value);
      return { count: 0 };
    },
    [{ operation: "get", kind: "fail" }],
    [{ kind: "max", metric: "count", limit: 0 }],
  );
  // Fail or time out the unguarded call: each is a finding on its own, so the
  // pairs that add a handled lookup failure to it are not minimal and never run.
  assert.deepStrictEqual(short(found), [
    ["passed", "fail get 1"],
    ["passed", "timeout get 1"],
    ["violation", "fail tell 1"],
    ["violation", "timeout tell 1"],
  ]);
  assert.ok(found.complete);
  assert.deepStrictEqual(found.candidates[2]?.issues, ["unhandled"]);
});

test("an unhandled first signal cannot implicate an unreached fallback", async () => {
  let failures = 0;
  const found = await probe(
    async (s) => {
      try {
        await s.read("get", value);
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
        if (error.kind === "fail") {
          failures += 1;
          // A varying agent tries the fallback once, then stops at the first fault.
          if (failures > 1) throw error;
          await s.read("backup", value);
        }
      }
      return { served: 1 };
    },
    [{ operation: "get", kind: "timeout" }],
    [{ kind: "min", metric: "served", limit: 1 }],
  );
  assert.equal(found.verdict, "incomplete");
  assert.deepStrictEqual(found.findings, []);
  const pairs = found.candidates.filter((c) => c.faults.length === 2);
  assert.equal(pairs.length, 2);
  for (const c of pairs) {
    assert.deepStrictEqual(c.treatments, new Treatments(0, 0, 1));
    assert.deepStrictEqual(c.evidence[1]?.issues, ["unhandled"]);
    assert.deepStrictEqual(
      c.evidence[1]?.events.filter((e) => e.rule).map((e) => e.rule),
      [1],
    );
  }
});

for (const varied of [false, true]) {
  test(`an exploration without a common site is not a pass (varied ${varied})`, async () => {
    const found = await probe(
      async (s) => {
        if (varied && s.number === 1) await s.call("tell", async () => undefined);
        return { count: 0 };
      },
      [{ operation: "tell", kind: "fail" }],
      [{ kind: "max", metric: "count", limit: 0 }],
      { trials: 2 },
    );
    assert.ok(found.complete && found.control === "passed" && found.candidates.length === 0);
    assert.equal(found.varied.length > 0, varied);
    assert.deepStrictEqual([found.verdict, exitCode(found)], ["incomplete", 3]);
  });
}

test("each effect goes only where it can fire", async () => {
  const found = await probe(
    async (s) => {
      for (const [op, action] of [
        ["get", () => s.read("get", value)],
        ["post", () => s.write("post", async () => new Receipt(true, true))],
        ["post", () => s.write("post", async () => new Receipt(true, false))],
      ] as const) {
        if (!(await tolerate(action))) s.mark(`lost-${op}`);
      }
      return { count: 0 };
    },
    [
      { operation: "get", kind: "replace", value: "stale" },
      { operation: "post", kind: "delay", ms: 5 },
    ],
    [{ kind: "max", metric: "count", limit: 0 }],
    { depth: 1 },
  );
  // Signals go everywhere they can fire; the definition's effects keep their
  // operation, and response_loss needs a commit.
  assert.deepStrictEqual(
    found.candidates.map((c) => [c.faults[0]?.kind, c.faults[0]?.operation, c.faults[0]?.invocation]),
    [
      ["fail", "get", 1],
      ["timeout", "get", 1],
      ["replace", "get", 1],
      ["fail", "post", 1],
      ["timeout", "post", 1],
      ["response_loss", "post", 1],
      ["delay", "post", 1],
      ["fail", "post", 2],
      ["timeout", "post", 2],
      ["delay", "post", 2],
    ],
  );
  assert.ok(found.verdict === "passed" && found.complete);
});

test("a custom fault is explored on its own operation", async () => {
  const stale: Intervention = async () => "fail";
  const recorded: number[] = [];
  const progress = (count: number): void => {
    recorded.push(count);
  };
  const plan = Experiment.parse(
    {
      apiVersion: "perturb.dev/v1",
      name: "probe",
      target: "probe",
      hypothesis: "Explore the probe.",
      trials: 1,
      seed: 0,
      faults: [{ operation: "get", kind: "stale" }],
      checks: [{ kind: "max", metric: "count", limit: 0 }],
    },
    { custom: new Set(["stale"]) },
  );
  const found = await explore(
    plan,
    async (s) => {
      for (const op of ["get", "backup"]) {
        if (!(await tolerate(() => s.read(op, value)))) s.mark("lost");
      }
      return { count: 0 };
    },
    { target: "probe", operations: { get: "read", backup: "read" }, depth: 1, interventions: { stale }, progress },
  );
  assert.deepStrictEqual(short(found), [
    ["passed", "fail get 1"],
    ["passed", "timeout get 1"],
    ["passed", "stale get 1"],
    ["passed", "fail backup 1"],
    ["passed", "timeout backup 1"],
  ]);
  // The progress hook hears of each recorded candidate, not of the control (#73).
  assert.deepStrictEqual(recorded, [1, 2, 3, 4, 5]);
});

// A search of one read with a custom kind that continues; the workload handles
// the signals and stands in for the adapter that reports what the effect did.
function staleSearch(version: string, report?: (s: Session) => void): Promise<Exploration> {
  const stale: Intervention = async () => "continue";
  const plan = Experiment.parse(
    {
      apiVersion: version,
      name: "exposure",
      target: "exposure",
      hypothesis: "A stale price is noticed.",
      trials: 2,
      seed: 0,
      faults: [{ operation: "price", kind: "stale" }],
      checks: [{ kind: "max", metric: "done", limit: 1 }],
    },
    { custom: new Set(["stale"]) },
  );
  return explore(
    plan,
    async (s) => {
      if (!(await tolerate(() => s.read("price", async () => "fresh")))) return { done: 1 };
      if (s.treatment) report?.(s);
      return { done: 1 };
    },
    { target: "exposure", operations: { price: "read" }, depth: 1, interventions: { stale } },
  );
}

function staleCandidate(found: Exploration): Candidate {
  const [candidate, ...others] = found.candidates.filter((c) => c.faults[0]?.kind === "stale");
  assert.ok(candidate !== undefined && others.length === 0);
  return candidate;
}

test("exploration counts an unreported custom effect as missed", async () => {
  const candidate = staleCandidate(await staleSearch("perturb.dev/v3alpha1"));
  assert.deepStrictEqual([candidate.verdict, candidate.issues], ["incomplete", ["unexposed-1"]]);
  assert.deepStrictEqual([candidate.treatments.passed, candidate.treatments.missed], [0, 2]);
  assert.deepStrictEqual(candidate.exposures, [new Exposure(0, 0, 2)]);
  // Negative control: v1 cannot tell that the effect changed nothing.
  const v1 = staleCandidate(await staleSearch("perturb.dev/v1"));
  assert.deepStrictEqual([v1.verdict, v1.treatments.passed], ["passed", 2]);
});

test("a placement that changed nothing is ineffective, not a pass", async () => {
  const found = await staleSearch("perturb.dev/v3alpha1", (s) => s.expose(1, 1, false));
  const candidate = staleCandidate(found);
  assert.deepStrictEqual([candidate.verdict, candidate.issues], ["ineffective", ["unexposed-1"]]);
  assert.deepStrictEqual(candidate.exposures, [new Exposure(0, 2, 0)]);
  assert.equal(found.candidates.filter((c) => c.verdict === "passed").length, 2);
  assert.deepStrictEqual([found.boundary?.ineffective, found.boundary?.incomplete], [1, 0]);
  // A placement that changed nothing leaves the search complete and passing.
  assert.deepStrictEqual([found.complete, found.verdict], [true, "passed"]);
  // When nothing passed, the search shows nothing about the faults.
  const nothing = new ExplorationClass(
    found.design,
    found.variant,
    found.depth,
    found.budget,
    found.control,
    [candidate],
    found.complete,
    found.varied,
    found.boundary,
    found.baseline,
  );
  assert.equal(nothing.verdict, "incomplete");
  assert.equal(compareSearches(found, found).verdict, "passed");
  assert.deepStrictEqual(compareSearches(nothing, nothing).reasons, ["every later candidate changed nothing"]);
  const document = JSON.parse(JSON.stringify(found.document())) as {
    candidates: { verdict: string }[];
    boundary: { [key: string]: unknown };
  };
  readExplorationDocument(document as unknown as JsonObject);
  const forged = document.candidates.find((c) => c.verdict === "ineffective");
  assert.ok(forged !== undefined);
  forged.verdict = "incomplete";
  document.boundary["ineffective"] = 0;
  document.boundary["incomplete"] = 1;
  assert.throws(() => readExplorationDocument(document as unknown as JsonObject), /changed nothing/);
  // Negative control: an unreported effect is not known to have changed nothing.
  assert.equal(staleCandidate(await staleSearch("perturb.dev/v3alpha1", () => undefined)).verdict, "incomplete");
  // Negative control: an effect that applied passes.
  const applied = await staleSearch("perturb.dev/v3alpha1", (s) => s.expose(1, 1, true));
  assert.equal(staleCandidate(applied).verdict, "passed");
});

test("a committed check names a write that never commits", async () => {
  // The write posts nothing in any arm, so no event and no fault shows that it
  // is a write: only the committed check and the registrations do. A boundary
  // that lists its call as a plain call is a document no host could produce
  // (#61, #71).
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v3alpha1",
    name: "zero",
    target: "zero",
    hypothesis: "A refused post credits no attempt.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "post", kind: "delay", ms: 1 }],
    checks: [{ kind: "committed", operation: "post", metric: "credited" }],
  });
  const found = await explore(
    plan,
    async (s: Session) => {
      await tolerate(() => s.write("post", async () => new Receipt(0, false)));
      return { credited: 0 };
    },
    { target: "zero", operations: { post: "write" }, depth: 1 },
  );
  const document = JSON.parse(JSON.stringify(found.document())) as {
    boundary: { calls: { capability: string; committed: boolean }[] };
  };
  assert.deepStrictEqual(
    document.boundary.calls.map((c) => [c.capability, c.committed]),
    [["write", false]],
  );
  assert.deepStrictEqual(
    [readExplorationDocument(document as unknown as JsonObject).verdict, found.verdict],
    ["passed", "passed"],
  );
  (document.boundary.calls[0] as { capability: string }).capability = "call";
  assert.throws(
    () => readExplorationDocument(document as unknown as JsonObject),
    /registered capability/,
  );
});

test("the budget bounds the runs and leaves the search incomplete", async () => {
  const cut = await search(SAFETY, "broken", { budget: 4 });
  assert.deepStrictEqual([cut.candidates.length, cut.complete], [4, false]);
  assert.deepStrictEqual([cut.verdict, exitCode(cut)], ["incomplete", 3]);
  const found = await search(SAFETY, "broken", { budget: 5 });
  assert.deepStrictEqual([found.verdict, found.complete, exitCode(found)], ["violation", false, 1]);
});

test("parallel executions overlap, finish in reverse, and commit in proposal order", async () => {
  const plan = definition([{ operation: "get", kind: "fail", invocation: 10 }], [
    { kind: "max", metric: "lost", limit: 0 },
  ]);
  let active = 0;
  let maximum = 0;
  let finishSecond!: () => void;
  const secondFinished = new Promise<void>((resolve) => {
    finishSecond = resolve;
  });
  const finishes: string[] = [];
  const scenario: Scenario = async (s) => {
    let lost = 0;
    try {
      await s.call("get", value);
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      lost = 1;
      active += 1;
      maximum = Math.max(maximum, active);
      if (error.kind === "fail") {
        await secondFinished;
        await new Promise<void>((resolve) => setTimeout(resolve, 15));
        finishes.push("fail");
      } else if (error.kind === "timeout") {
        finishes.push("timeout");
        finishSecond();
      } else {
        finishes.push(error.kind);
      }
      active -= 1;
    }
    return { lost };
  };
  const found = await explore(plan, scenario, {
    target: "probe",
    operations: { get: "call" },
    parallel: 2,
  });
  assert.ok(maximum > 1, `overlap was ${maximum}`);
  assert.deepStrictEqual(finishes.slice(0, 2), ["timeout", "fail"]);
  assert.deepStrictEqual(
    found.candidates.slice(0, 2).map((candidate) => candidate.faults[0]?.kind),
    ["fail", "timeout"],
  );
});

test("parallel cancellation awaits every in-flight candidate", async () => {
  const plan = definition([{ operation: "get", kind: "fail", invocation: 10 }], [
    { kind: "max", metric: "lost", limit: 0 },
  ]);
  const controller = new AbortController();
  let started = 0;
  let signalStarted!: () => void;
  const bothStarted = new Promise<void>((resolve) => {
    signalStarted = resolve;
  });
  let finished = 0;
  const scenario: Scenario = async (s) => {
    try {
      await s.call("get", value);
      return { lost: 0 };
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      started += 1;
      if (started === 2) signalStarted();
      await new Promise<void>((resolve) => {
        controller.signal.addEventListener("abort", () => resolve(), { once: true });
      });
      finished += 1;
      return { lost: 1 };
    }
  };
  const cancelled = explore(plan, scenario, {
    target: "probe",
    operations: { get: "call" },
    parallel: 2,
    signal: controller.signal,
  });
  await bothStarted;
  const reason = new Error("operator stopped");
  controller.abort(reason);
  await assert.rejects(cancelled, (error: unknown) => error === reason);
  assert.equal(finished, 2);
});

test("cancellation at commit prevents recording buffered results", async () => {
  const plan = Experiment.load(join(ROOT, "experiments/budget/search-down.json"));
  const [scenario, operations] = builtin(plan.target, "fixed");
  const controller = new AbortController();
  const recorded: number[] = [];
  await assert.rejects(
    explore(plan, scenario, {
      target: plan.target,
      operations,
      parallel: 8,
      budget: 2,
      signal: controller.signal,
      progress: (count) => {
        recorded.push(count);
        controller.abort();
      },
    }),
    (error: unknown) => error === controller.signal.reason,
  );
  assert.deepStrictEqual(recorded, [1]);
});

test("parallel cuts count only supersets of committed findings", async () => {
  const plan = Experiment.load(join(ROOT, "experiments/budget/search-down.json"));
  const [scenario, operations] = builtin(plan.target, "broken");
  const settings = { target: plan.target, operations, variant: "broken", depth: 3 };
  const limit = SEARCH_LIMIT.bytes;
  try {
    const prefix = await explore(plan, scenario, { ...settings, budget: 10 });
    for (const cut of ["budget", "stop", "size", "none"]) {
      // Leave room for the boundary counts but not another candidate.
      SEARCH_LIMIT.bytes = cut === "size" ? pythonJson(prefix.document(), "compact").length + 200 : limit;
      const run = async (parallel: number): Promise<Exploration> => {
        let recorded = 0;
        return explore(plan, scenario, {
          ...settings,
          parallel,
          budget: cut === "budget" ? 10 : 256,
          stop: () => cut === "stop" && recorded >= 10,
          progress: (count) => { recorded = count; },
        });
      };
      const serial = await run(1);
      const workers = await run(8);
      assert.ok(workers.boundary !== null);
      assert.equal(workers.complete, cut === "none");
      if (cut !== "none") {
        const omitted = workers.boundary[cut === "stop" ? "stopped" : (cut as "size" | "budget")];
        assert.deepStrictEqual([workers.candidates.length, omitted, workers.boundary.superset], [10, 10, 1], cut);
      }
      const bytes = pythonJson(workers.document(), "compact");
      assert.equal(bytes, pythonJson(serial.document(), "compact"), cut);
      assert.equal(pythonJson(readExplorationDocument(JSON.parse(bytes) as JsonObject).document(), "compact"), bytes);
    }
  } finally {
    SEARCH_LIMIT.bytes = limit;
  }
});

test("a frontier added after the proposal cursor reaches an empty queue is searched", async () => {
  const plan = definition([{ operation: "first", kind: "fail", invocation: 10 }], [
    { kind: "max", metric: "lost", limit: 0 },
  ]);
  const found = await explore(
    plan,
    async (s) => {
      let failedFirst = false;
      try {
        await s.call("first", value);
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
        failedFirst = true;
      }
      if (failedFirst) await s.call("later", value);
      return { lost: 0 };
    },
    { target: "probe", operations: { first: "call", later: "call" }, parallel: 4, depth: 2 },
  );
  assert.ok(found.candidates.some((candidate) => candidate.faults.length === 2));
  assert.equal(found.complete, true);
});

test("a cut search resumes from verified frontiers without re-running saved candidates", async () => {
  const fixture = JSON.parse(readFileSync(join(ROOT, "conformance/parallel-search.json"), "utf8")) as {
    plan: string;
    variant: string;
    depth: number;
    cutBudget: number;
    budget: number;
    serial: number;
    parallel: number;
    candidates: number;
  };
  const plan = Experiment.load(join(ROOT, fixture.plan));
  const [base, operations] = builtin(plan.target, fixture.variant);
  let calls = 0;
  const scenario: Scenario = async (s) => {
    calls += 1;
    return base(s);
  };
  const settings = {
    target: plan.target,
    operations,
    variant: fixture.variant,
    depth: fixture.depth,
  };
  const serial = await explore(plan, scenario, {
    ...settings,
    budget: fixture.budget,
    parallel: fixture.serial,
  });
  const cut = await explore(plan, scenario, {
    ...settings,
    budget: fixture.cutBudget,
    parallel: fixture.serial,
  });
  assert.deepStrictEqual([cut.candidates.length, cut.complete], [fixture.cutBudget, false]);
  const beforeResume = calls;
  const directory = temporary();
  try {
    const path = join(directory, "cut.json");
    writeFileSync(path, pythonJson(cut.document(), "compact"));
    await assert.rejects(
      explore(plan, scenario, { ...settings, variant: "broken", resume: path }),
      /Resume variant differs/,
    );
    const resumed = await explore(plan, scenario, {
      ...settings,
      budget: fixture.budget,
      parallel: fixture.parallel,
      resume: path,
      manifest: { source: "continued" },
    });
    assert.equal(calls - beforeResume, 2 * plan.trials * (fixture.candidates - fixture.cutBudget));
    assert.equal(pythonJson(resumed.document(), "compact"), pythonJson(serial.document(), "compact"));
    assert.equal(resumed.candidates.length, fixture.candidates);

    const completePath = join(directory, "complete.json");
    writeFileSync(completePath, pythonJson(serial.document(), "compact"));
    const beforeCompleteResume = calls;
    await assert.rejects(
      explore(plan, scenario, { ...settings, resume: completePath, signal: AbortSignal.abort() }),
      { name: "AbortError" },
    );
    const unchanged = await explore(plan, scenario, { ...settings, budget: fixture.budget, resume: completePath });
    assert.equal(calls, beforeCompleteResume);
    assert.equal(pythonJson(unchanged.document(), "compact"), pythonJson(serial.document(), "compact"));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

/** A v3alpha1 definition of three calls to get, each explored with fail and timeout. */
function looks(): Experiment {
  return Experiment.parse({
    ...definition([{ operation: "get", kind: "fail", invocation: 10 }], [{ kind: "max", metric: "lost", limit: 0 }]).definition(),
    apiVersion: "perturb.dev/v3alpha1",
  });
}

/** Look three times; reached names the fault an arm met, which then may wait or stop the search. */
function looking(reached: (fault: string, s: Session) => Promise<void>): Scenario {
  return async (s) => {
    for (let n = 1; n <= 3; n += 1) {
      try {
        await s.call("get", value);
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
        await reached(`${error.kind} ${n}`, s);
      }
    }
    return { lost: 0 };
  };
}

function gate(): [Promise<void>, () => void] {
  let open!: () => void;
  const opened = new Promise<void>((resolve) => {
    open = resolve;
  });
  return [opened, open];
}

const LOOKS = { target: "probe", operations: { get: "call" }, depth: 1 } as const;

/** The search as a reader takes it from its explore.json. */
function reread(found: Exploration): Exploration {
  return readExplorationDocument(JSON.parse(pythonJson(found.document(), "compact")) as JsonObject);
}

/** Resuming cut must give the bytes of an uninterrupted search. */
async function continues(cut: Exploration): Promise<void> {
  const directory = temporary();
  try {
    const path = join(directory, "cut.json");
    writeFileSync(path, pythonJson(cut.document(), "compact"));
    const calm = looking(async () => {});
    const resumed = await explore(looks(), calm, { ...LOOKS, resume: path });
    const whole = await explore(looks(), calm, LOOKS);
    assert.equal(whole.candidates.length, 6);
    assert.equal(pythonJson(resumed.document(), "compact"), pythonJson(whole.document(), "compact"));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

test("a stop amid parallel work keeps the completed prefix and no aborted candidate", async () => {
  // The third candidate waits for the first two to be recorded, so a search
  // that waits for its whole batch first reaches the deadline instead.
  const [recorded, record] = gate();
  const [later, finishLater] = gate();
  let halt = false;
  let started = 0;
  const cut = await explore(
    looks(),
    looking(async (fault, s) => {
      started += 1;
      if (fault === "timeout 2") {
        // Completes after the interrupted candidate's place: never recorded.
        void Promise.resolve().then(() => setTimeout(finishLater, 20));
      }
      if (fault === "fail 2") {
        await recorded;
        await later;
        halt = true;
        await s.call("get", value);
      }
    }),
    {
      ...LOOKS,
      parallel: 3,
      stop: () => halt,
      progress: (count) => {
        if (count === 2) record();
      },
    },
  );
  assert.deepStrictEqual(short(cut), [["passed", "fail get 1"], ["passed", "timeout get 1"]]);
  assert.ok(started > 3, "a completed candidate's place was not filled");
  assert.deepStrictEqual([cut.complete, cut.verdict, cut.boundary?.stopped], [false, "incomplete", 4]);
  await continues(cut);
});

test("a stop at a commit drops the next candidate even if it had completed", async () => {
  const [second, finishSecond] = gate();
  let halt = false;
  const reached: string[] = [];
  const cut = await explore(
    looks(),
    looking(async (fault) => {
      reached.push(fault);
      if (fault === "timeout 1") setTimeout(finishSecond, 0);
      if (fault === "fail 1") {
        await second;
        await new Promise<void>((resolve) => setTimeout(resolve, 20));
      }
    }),
    {
      ...LOOKS,
      parallel: 2,
      stop: () => halt,
      progress: () => {
        halt = true;
      },
    },
  );
  assert.deepStrictEqual(short(cut), [["passed", "fail get 1"]]);
  assert.deepStrictEqual(reached, ["fail 1", "timeout 1"]);
  assert.equal(cut.boundary?.stopped, 5);
  await continues(cut);
});

test("a stop after any candidate gives the serial search's bytes", async () => {
  const plan = Experiment.load(join(ROOT, "experiments/budget/search-down.json"));
  const [scenario, operations] = builtin(plan.target, "broken");
  const settings = { target: plan.target, operations, variant: "broken", depth: 3 };
  const count = (await explore(plan, scenario, settings)).candidates.length;
  for (let at = 1; at <= count; at += 1) {
    const run = async (parallel: number): Promise<string> => {
      let recorded = 0;
      const found = await explore(plan, scenario, {
        ...settings,
        parallel,
        stop: () => recorded >= at,
        progress: (n) => { recorded = n; },
      });
      assert.deepStrictEqual([found.candidates.length, found.complete], [at, at === count]);
      return pythonJson(found.document(), "compact");
    };
    assert.equal(await run(8), await run(1), `stop after ${at}`);
  }
});

test("a stop seen once between candidates starts nothing more", async () => {
  for (const parallel of [1, 4]) {
    let arms = 0;
    let ended = 0;
    let polls = 0;
    const found = await explore(
      looks(),
      async (s) => {
        arms += 1;
        const metrics = await looking(async () => {})(s);
        ended += 1;
        return metrics;
      },
      // True exactly once, at the first poll after the control's own last one.
      { ...LOOKS, parallel, stop: () => ended === 1 && ++polls === 2 },
    );
    assert.deepStrictEqual([arms, found.control, found.candidates.length], [1, "passed", 0]);
    assert.deepStrictEqual([found.complete, found.boundary?.stopped], [false, 6]);
  }
});

test("resuming an interrupted baseline runs its controls again", async () => {
  let arms = 0;
  const calm = looking(async () => {});
  const cut = await explore(looks(), calm, { ...LOOKS, stop: () => true });
  assert.deepStrictEqual([cut.control, cut.candidates.length], ["incomplete", 0]);
  await continues(cut);
  // Negative control: a failing control decided the search, so nothing reruns.
  const lost: Scenario = async (s) => {
    arms += 1;
    await calm(s);
    return { lost: 1 };
  };
  const failing = reread(await explore(looks(), lost, LOOKS));
  assert.deepStrictEqual([failing.control, arms], ["violation", 1]);
  assert.equal(await exploreVerified(looks(), lost, { ...LOOKS, resume: failing }), failing);
  assert.equal(arms, 1);
  // Nor does a control left undecided by anything but an abort.
  for (const [scenario, plan, issue] of [
    [async () => { throw new Error("defect"); }, looks(), "infrastructure"],
    [async () => ({}), looks(), "missing-1"],
    [
      async () => {
        await new Promise<void>((resolve) => setTimeout(resolve, 250));
        return { lost: 0 };
      },
      Experiment.parse({ ...looks().definition(), deadline_ms: 100 }),
      "deadline",
    ],
  ] as [Scenario, Experiment, string][]) {
    const undecided = reread(await explore(plan, scenario, LOOKS));
    assert.deepStrictEqual([undecided.control, undecided.boundary?.baseline[0]?.issues], ["incomplete", [issue]]);
    assert.equal(await exploreVerified(plan, calm, { ...LOOKS, resume: undecided }), undecided);
  }
});

test("a stop seen once by a running candidate stops the search", async () => {
  for (const parallel of [1, 4]) {
    let halt = false;
    const found = await explore(
      looks(),
      looking(async (fault) => {
        if (fault === "fail 1") halt = true;
      }),
      {
        ...LOOKS,
        parallel,
        stop: () => {
          const once = halt;
          halt = false;
          return once;
        },
      },
    );
    assert.ok(!found.candidates.some((c) => c.issues.includes("aborted")));
    assert.equal(found.complete, false);
    await continues(found);
  }
});

test("a deadline or infrastructure error is recorded while a stop holds, and an abort is not", async () => {
  const plan = Experiment.parse({
    ...looks().definition(),
    deadline_ms: 100,
    checks: [{ kind: "evaluator", name: "sound" }],
  });
  delete process.env["PERTURB_STOP"];
  for (const env of [false, true]) {
    for (const parallel of [1, 4]) {
      for (const issue of ["infrastructure", "deadline", "aborted"]) {
        let halt = false;
        const hold = (): void => {
          if (env) process.env["PERTURB_STOP"] = "1";
          else halt = true;
        };
        try {
          let defect = false;
          const found = await explore(
            plan,
            async (s) => {
              let first = false;
              await looking(async (fault) => {
                if (fault !== "fail 1") return;
                first = true;
                if (issue === "infrastructure") return;
                hold();
                // The arm sees the stop before it ends in its own way.
                await assert.rejects(s.call("get", value), ExperimentStopped);
                if (issue === "deadline") await new Promise<void>((resolve) => setTimeout(resolve, 250));
              })(s);
              return { lost: first ? 1 : 0 };
            },
            {
              ...LOOKS,
              parallel,
              stop: () => halt,
              evaluators: {
                // Judging follows the arm's last poll, so its error is no abort.
                sound: (observation) => {
                  if (observation.metrics.get("lost") !== 1) return true;
                  defect = true;
                  hold();
                  throw new Error("defect");
                },
              },
            },
          );
          const recorded = issue === "aborted" ? [] : [["incomplete", [issue]]];
          const label = `${issue}, ${env ? "PERTURB_STOP" : "predicate"}, parallel ${parallel}`;
          assert.equal(defect, issue === "infrastructure", label);
          assert.deepStrictEqual(found.candidates.map((c) => [c.verdict, c.issues]), recorded, label);
          assert.deepStrictEqual([found.complete, found.boundary?.stopped], [false, 6 - recorded.length], label);
          assert.deepStrictEqual(reread(found).document()["candidates"], found.document()["candidates"]);
        } finally {
          delete process.env["PERTURB_STOP"];
        }
      }
    }
  }
});

test("a resumed search copies more calls than an argument list holds", async () => {
  const calm = looking(async () => {});
  const cut = reread(await explore(looks(), calm, { ...LOOKS, budget: 1 }));
  const saved = cut.boundary as Boundary;
  const varied = new Array<VariedCall>(200_000).fill(new VariedCall(0, "get", "agent", 9, 1));
  const large = new ExplorationClass(
    cut.design, cut.variant, cut.depth, cut.budget, cut.control, cut.candidates, cut.complete,
    varied, saved, cut.baseline, cut.registered, cut.manifest,
  );
  const resumed = await exploreVerified(looks(), calm, { ...LOOKS, resume: large, stop: () => true });
  assert.deepStrictEqual([resumed.varied.length, resumed.candidates.length], [200_000, 1]);
});

test("a resumed search ends at the uninterrupted search's size cut for its budget", async () => {
  const calm = looking(async () => {});
  const at = (budget: number, resume?: Exploration): Promise<Exploration> =>
    exploreVerified(looks(), calm, { ...LOOKS, budget, ...(resume !== undefined ? { resume } : {}) });
  const bytes = (found: Exploration): string => pythonJson(found.document(), "compact");
  const limit = SEARCH_LIMIT.bytes;
  try {
    // The least limit that has room for three candidates under a one-digit budget.
    SEARCH_LIMIT.bytes = bytes(await at(3)).length;
    while ((await at(3)).candidates.length < 3) SEARCH_LIMIT.bytes += 1;
    const saved = reread(await at(3));
    assert.deepStrictEqual([saved.candidates.length, saved.boundary?.budget], [3, 3]);
    for (const [budget, count] of [[4, 3], [10000, 2]] as const) {
      const whole = await at(budget);
      assert.deepStrictEqual([whole.candidates.length, whole.boundary?.size], [count, 6 - count]);
      const resumed = await at(budget, saved);
      assert.equal(bytes(resumed), bytes(whole));
      assert.equal(bytes(reread(resumed)), bytes(resumed));
    }
  } finally {
    SEARCH_LIMIT.bytes = limit;
  }
});

test("Search discards an in-flight superset only when its earlier finding commits", () => {
  const plan = definition([{ operation: "get", kind: "fail", invocation: 10 }], [
    { kind: "max", metric: "lost", limit: 0 },
  ]);
  const search = new Search(effects(plan, [], null));
  const site = new Site("get", "agent", 1, "call", false);
  const prefix = new Fault("get", "timeout", "agent", null, 1);
  search.add([], [site]);
  search.add([prefix], [site]);
  const first = search.next() as Fault[];
  const finding = search.next() as Fault[];
  assert.equal(finding[0]?.kind, "timeout");
  const superset = search.next() as Fault[];
  assert.deepStrictEqual(superset.map((fault) => fault.kind), ["timeout", "fail"]);
  search.commit(first, "passed");
  search.commit(finding, "violation");
  assert.equal(search.discardIfSuperset(superset), true);
  assert.equal(search.superset, 1);
});

test("a failing control ends the search before any fault", async () => {
  const found = await probe(async () => ({ count: 2 }), [{ operation: "get", kind: "fail" }], [
    { kind: "max", metric: "count", limit: 1 },
  ]);
  assert.deepStrictEqual([found.control, found.verdict, found.candidates.length], ["violation", "violation", 0]);
  // The definition's rows stay in memory, so a caller can say why the control failed.
  assert.deepStrictEqual(
    found.baseline.map((row) => [row.arm, row.outcome, row.issues]),
    [["control", "Failed", ["check-1"]]],
  );
});

test("evidence is the first trial that shows the verdict", async () => {
  const found = await probe(
    async (s) => {
      if (!(await tolerate(() => s.read("get", value)))) {
        if (s.number === 1) s.mark("degraded");
        else return { zeta: 1, count: 1 };
      }
      return { zeta: 1, count: 0 };
    },
    [{ operation: "get", kind: "fail" }],
    [{ kind: "max", metric: "count", limit: 0 }],
    { trials: 3, depth: 1 },
  );
  assert.deepStrictEqual(
    found.candidates[0]?.evidence.map((r) => [r.trial, r.arm, r.outcome]),
    [
      [2, "control", "Passed"],
      [2, "treatment", "Failed"],
    ],
  );
  const candidates = found.document()["candidates"] as JsonObject[];
  const row = (candidates[0]?.["evidence"] as JsonObject[])[1] as JsonObject;
  assert.deepStrictEqual(Object.keys(row), ["trial", "arm", "outcome", "issues", "metrics", "events"]);
  assert.deepStrictEqual(Object.keys(row["metrics"] as JsonObject), ["count", "zeta"]);
  assert.deepStrictEqual((row["events"] as JsonObject[])[1], {
    seq: 2,
    kind: "inject",
    name: "fail",
    agent: "agent",
    rule: 1,
  });
  const missed = await probe(
    async (s) => {
      // The treatment takes another path, so a fault on the lookup misses.
      if (!s.treatment) await s.read("get", value);
      return { count: 0 };
    },
    [{ operation: "get", kind: "fail" }],
    [{ kind: "max", metric: "count", limit: 0 }],
  );
  const first = missed.candidates[0];
  assert.ok(first !== undefined);
  assert.deepStrictEqual([first.verdict, first.issues], ["incomplete", ["miss-1"]]);
  assert.deepStrictEqual(
    first.evidence.map((r) => [r.arm, r.outcome]),
    [
      ["control", "Passed"],
      ["treatment", "Not Exercised"],
    ],
  );
});

/**
 * A scripted model that takes another path in some trials: it checks the
 * policy (tell) in trial 2; it answers from memory, without the lookup (get),
 * in the treatment of trial 2; and when a refund (post) has no answer it reads
 * the status (backup) before trying again, except in trial 3, where it retries
 * blindly.
 */
async function varies(s: Session): Promise<MetricsLike> {
  let refunds = 0;
  const refund = async (): Promise<Receipt<boolean>> => {
    refunds += 1;
    return new Receipt(true, true);
  };
  const status = async (): Promise<string> => (refunds ? "paid" : "missing");
  try {
    if (!(s.treatment && s.number === 2)) await s.read("get", value);
    if (s.number === 2) await s.call("tell", value);
    try {
      await s.write("post", refund);
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      if (s.number === 3 || (await s.read("backup", status)) === "missing") await s.write("post", refund);
    }
  } catch (error) {
    if (!(error instanceof Injected)) throw error;
    s.mark("handoff");
  }
  return { count: refunds };
}

test("an agent that varies is explored only where every trial goes", async () => {
  const found = await probe(varies, [{ operation: "post", kind: "response_loss" }], [
    { kind: "max", metric: "count", limit: 1 },
  ], { trials: 3 });
  assert.deepStrictEqual([found.verdict, found.complete], ["violation", true]);
  assert.deepStrictEqual(short(found), [
    ["incomplete", "fail get 1"],
    ["incomplete", "timeout get 1"],
    ["passed", "fail post 1"],
    ["passed", "timeout post 1"],
    ["violation", "response_loss post 1"],
    ["passed", "fail post 1", "fail post 2"],
    ["passed", "fail post 1", "timeout post 2"],
    ["passed", "fail post 1", "response_loss post 2"],
    ["passed", "timeout post 1", "fail post 2"],
    ["passed", "timeout post 1", "timeout post 2"],
    ["passed", "timeout post 1", "response_loss post 2"],
  ]);
  // The lookup's faults missed the treatment that skipped it: counted as
  // missed, not as passed, and the candidates are never extended.
  assert.deepStrictEqual(
    found.candidates.slice(0, 5).map((c) => [c.treatments.passed, c.treatments.failed, c.treatments.missed]),
    [
      [2, 0, 1],
      [2, 0, 1],
      [3, 0, 0],
      [3, 0, 0],
      [2, 1, 0],
    ],
  );
  assert.deepStrictEqual(
    found.candidates[4]?.evidence.map((r) => [r.trial, r.outcome]),
    [
      [3, "Passed"],
      [3, "Failed"],
    ],
  );
  // Calls only some trials made are listed, not explored.
  assert.deepStrictEqual(found.varied, [
    new VariedCall(0, "tell", "agent", 1, 1),
    new VariedCall(3, "backup", "agent", 1, 2),
    new VariedCall(4, "backup", "agent", 1, 2),
  ]);
  // The other SDKs write the same document for the same agent.
  const golden = readFileSync(join(ROOT, "conformance/explore-varied.json"), "utf8").replace(/\r\n?/g, "\n");
  assert.equal(`${pythonJson(found.document(), "indented")}\n`, golden);
});

test("a control that fails during the search is not a finding", async () => {
  let controls = 0;
  const found = await probe(
    async (s) => {
      if (!(await tolerate(() => s.read("get", value)))) s.mark("degraded");
      // Like a sampled model, it breaks the check once with no fault at all:
      // in the second control it runs, the first candidate's.
      if (!s.treatment) {
        controls += 1;
        if (controls === 2) return { count: 1 };
      }
      return { count: 0 };
    },
    [{ operation: "get", kind: "fail" }],
    [{ kind: "max", metric: "count", limit: 0 }],
  );
  assert.deepStrictEqual(short(found), [
    ["incomplete", "fail get 1"],
    ["passed", "timeout get 1"],
  ]);
  const first = found.candidates[0];
  assert.ok(first !== undefined);
  assert.deepStrictEqual([first.issues, first.treatments], [["check-1"], new Treatments(0, 0, 0)]);
  assert.deepStrictEqual(
    first.evidence.map((r) => [r.arm, r.outcome]),
    [["control", "Failed"]],
  );
  assert.deepStrictEqual([found.verdict, found.findings], ["incomplete", []]);
});

for (const bad of [
  { depth: 0 },
  { depth: 17 },
  { budget: 0 },
  { budget: 10001 },
  { parallel: 0 },
  { parallel: 65 },
  { depth: 1.5 },
]) {
  test(`search settings are bounded (${JSON.stringify(bad)})`, async () => {
    await assert.rejects(search(SAFETY, "fixed", bad), (error: unknown) => {
      assert.ok(error instanceof ValidationError);
      assert.match(
        error.message,
        /^(depth must be from 1 to 16|budget must be from 1 to 10000|parallel must be from 1 to 64)$/,
      );
      return true;
    });
  });
}

test("writing an exploration replaces its findings and refuses other evidence", async () => {
  const directory = temporary();
  try {
    const plan = Experiment.load(join(ROOT, "experiments/refund.json"));
    reportExploration(await search(plan, "fixed"), directory);
    const findings = (): string[] => readdirSync(directory).filter((n) => /^finding-.*\.json$/.test(n)).sort();
    assert.equal(findings().length, 14);
    const finding = Experiment.load(join(directory, "finding-14.json"));
    assert.equal(finding.name, "refund-acknowledgement-loss-finding-14");
    reportExploration(await search(plan, "fixed", { depth: 1 }), directory);
    assert.deepStrictEqual(findings(), ["finding-1.json", "finding-2.json"]);
    const document = decode(readFileSync(join(directory, "explore.json"), "utf8"));
    assert.deepStrictEqual(document["findings"], [1, 2]);
    // The report embeds the same document, with "<" escaped for the script element.
    const page = readFileSync(join(directory, "explore.html"), "utf8");
    const embedded = (page.split('id="perturb-data">', 2)[1] as string).split("</script>", 1)[0] as string;
    assert.ok(!embedded.includes("<"));
    assert.deepStrictEqual(JSON.parse(embedded), JSON.parse(readFileSync(join(directory, "explore.json"), "utf8")));
    writeFileSync(join(directory, "pool.json"), "{}");
    await assert.rejects(
      search(plan, "fixed", { depth: 1 }).then((found) => reportExploration(found, directory)),
      /pool\.json/,
    );
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("the baseline runs only the definition's controls", async () => {
  // The definition's own treatment would abort, which ends a run: the baseline
  // must not run it, or the second control never runs (#54).
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "partial-baseline",
    target: "probe",
    hypothesis: "All planned controls must run before candidates are queued.",
    trials: 2,
    seed: 0,
    max_calls: 1,
    faults: [{ operation: "get", kind: "fail" }],
    checks: [{ kind: "max", metric: "count", limit: 0 }],
  });
  const options = { target: "probe", operations: { get: "read", tell: "call" }, depth: 1 } as const;
  const found = await explore(
    plan,
    async (s) => {
      if (!(await tolerate(() => s.read("get", value)))) await s.call("tell", value);
      return { count: 0 };
    },
    options,
  );
  assert.deepStrictEqual(
    found.baseline.map((r) => [r.trial, r.arm, r.outcome]),
    [
      [1, "control", "Passed"],
      [2, "control", "Passed"],
    ],
  );
  assert.deepStrictEqual([found.control, found.verdict, found.complete], ["passed", "incomplete", true]);
  assert.deepStrictEqual(
    found.candidates.map((c) => [c.faults[0]?.kind, c.verdict, c.issues]),
    [
      ["fail", "incomplete", ["aborted"]],
      ["timeout", "incomplete", ["aborted"]],
    ],
  );
  // Negative control: a control that fails still stops the search.
  const failed = await explore(
    plan,
    async (s) => {
      await s.read("get", value);
      return { count: 1 };
    },
    options,
  );
  assert.deepStrictEqual([failed.control, failed.verdict, failed.candidates.length], ["violation", "violation", 0]);
});

test("exploration honours PERTURB_STOP", async () => {
  delete process.env["PERTURB_STOP"];
  let calls = 0;
  try {
    const found = await probe(
      async (s) => {
        calls += 1;
        await tolerate(async () => {
          await s.read("get", value);
          await s.read("backup", value);
        });
        if (calls >= 4) process.env["PERTURB_STOP"] = "1";
        return { count: 0 };
      },
      [{ operation: "get", kind: "fail" }],
      [{ kind: "max", metric: "count", limit: 0 }],
      { depth: 1 },
    );
    assert.equal(found.control, "passed");
    assert.ok(!found.complete);
    assert.equal(found.verdict, "incomplete");
    assert.ok(found.candidates.length >= 1 && found.candidates.length < 4);
  } finally {
    delete process.env["PERTURB_STOP"];
  }
});

test("the frontier is lazy: it bounds the work and keeps an incomplete prefix", async () => {
  const found = await probe(
    async (s) => {
      let failedA = false;
      let missedB = false;
      let failedC = false;
      for (const op of ["get", "backup", "tell"]) {
        const ok = await tolerate(() => (op === "tell" ? s.call(op, value) : s.read(op, value)));
        if (!ok && op === "get") failedA = true;
        if (!ok && op === "backup") missedB = true;
        if (!ok && op === "tell") failedC = true;
      }
      if (missedB && failedC) return { count: 2 };
      if (missedB && !failedA) return {};
      return { count: 0 };
    },
    [{ operation: "get", kind: "fail" }],
    [{ kind: "max", metric: "count", limit: 0 }],
    { depth: 3 },
  );
  assert.equal(found.verdict, "violation");
  assert.ok(found.complete);
  assert.ok(found.candidates.some((c) => c.verdict === "violation" && c.faults.length === 3));
  const bounded = await probe(
    async (s) => {
      for (let n = 0; n < 32; n += 1) await tolerate(() => s.read("get", value));
      return { count: 0 };
    },
    [
      { operation: "get", kind: "replace", value: "a" },
      { operation: "get", kind: "replace", value: "b" },
    ],
    [{ kind: "max", metric: "count", limit: 0 }],
    { depth: 2, budget: 16 },
  );
  assert.deepStrictEqual(
    [bounded.candidates.length, bounded.complete, bounded.verdict],
    [16, false, "incomplete"],
  );
});

test("a search refuses independent sampling and a profile", async () => {
  const base = JSON.parse(
    readFileSync(join(ROOT, (decode(readFileSync(join(ROOT, "conformance/sampling.json"), "utf8"))["base"] as string)), "utf8"),
  ) as { [key: string]: unknown };
  await assert.rejects(search(Experiment.parse(base), "fixed", { depth: 1 }), /cannot sample independent trials/);
  const scripted: { [key: string]: unknown } = { ...base, trials: 2, sampling: "scripted" };
  delete scripted["tolerance"];
  delete scripted["confidence"];
  const directory = temporary();
  try {
    reportExploration(await search(Experiment.parse(scripted), "fixed", { depth: 1 }), directory);
    const path = join(directory, "explore.json");
    assert.equal(readExploration(path).design.sampling, "scripted");
    const document = JSON.parse(readFileSync(path, "utf8")) as { design: { sampling: string } };
    document.design.sampling = "independent";
    writeFileSync(path, JSON.stringify(document));
    assert.throws(() => readExploration(path), /cannot sample independent trials/);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
  const profiled = Experiment.load(join(ROOT, "experiments/profiles/refund-stale.json"));
  await assert.rejects(search(profiled, "fixed", { depth: 1 }), /a search cannot vary it/);
});

// The search boundary of a perturb.dev/v3alpha1 exploration (#38).

interface Vectors {
  readonly definition: string;
  readonly searches: { [name: string]: JsonObject };
  readonly cases: readonly JsonObject[];
}

// Decoded as the readers decode, so that 9.0 stays a decimal.
const VECTORS = decode(readFileSync(join(ROOT, "conformance/boundary.json"), "utf8")) as unknown as Vectors;
const SEARCHES = new Map<string, Promise<Exploration>>();

function boundaryRun(name: string): Promise<Exploration> {
  const settings = VECTORS.searches[name] as JsonObject;
  const raw = JSON.parse(
    readFileSync(join(ROOT, (settings["definition"] as string | undefined) ?? VECTORS.definition), "utf8"),
  ) as { [key: string]: unknown };
  for (const key of ["trials", "faults"]) if (key in settings) raw[key] = settings[key];
  const plan = Experiment.parse(raw);
  return search(plan, settings["variant"] as string, {
    depth: settings["depth"] as number,
    budget: settings["budget"] as number,
    ...("alone" in settings ? { alone: settings["alone"] as string[] } : {}),
  });
}

function boundarySearch(name: string): Promise<Exploration> {
  let found = SEARCHES.get(name);
  if (found === undefined) {
    found = boundaryRun(name);
    SEARCHES.set(name, found);
  }
  return found;
}

function edit(document: JsonObject, edits: readonly JsonObject[]): JsonObject {
  for (const change of edits) {
    const path = change["path"] as (string | number)[];
    let node = document as { [key: string]: unknown } | unknown[];
    for (const key of path.slice(0, -1)) {
      node = (node as { [key: string]: unknown })[key as string] as { [key: string]: unknown } | unknown[];
    }
    const last = path[path.length - 1] as string | number;
    if ("move" in change) {
      const [source, target] = change["move"] as [number, number];
      const array = (node as { [key: string]: unknown })[last as string] as unknown[];
      array.splice(target, 0, ...array.splice(source, 1));
    } else if (change["remove"] === true) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last as string];
    } else {
      (node as { [key: string]: unknown })[last as string] = clone(change["value"]);
    }
  }
  return document;
}

/** A copy that keeps a decoded decimal, which structuredClone would turn into an object. */
function clone(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(clone);
  if (value !== null && typeof value === "object" && !("lexeme" in value)) {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, clone(v)]));
  }
  return value;
}

function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value !== null && typeof value === "object") {
    if ("lexeme" in value) return `float:${String((value as { lexeme: unknown }).lexeme)}`;
    const obj = value as { [key: string]: unknown };
    return `{${Object.keys(obj)
      .sort()
      .map((k) => `${JSON.stringify(k)}:${canonical(obj[k])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value) ?? "undefined";
}

for (const vector of VECTORS.cases) {
  test(`boundary vector ${String(vector["name"])}`, async () => {
    const found = await boundarySearch(vector["search"] as string);
    const document = edit(JSON.parse(JSON.stringify(found.document())) as JsonObject, vector["edits"] as JsonObject[]);
    let read: Exploration;
    try {
      read = readExplorationDocument(document);
    } catch (error) {
      if (!(error instanceof ValidationError)) throw error;
      assert.ok(!("accepted" in vector), `refused ${String(vector["name"])}: ${error.message}`);
      return;
    }
    assert.ok("accepted" in vector, `accepted the forgery ${String(vector["name"])}`);
    const expected = vector["accepted"] as JsonObject;
    assert.equal(canonical(read.document()), canonical(document));
    assert.deepStrictEqual([read.verdict, read.complete], [expected["verdict"], expected["complete"]]);
    const boundary = document["boundary"] as JsonObject;
    for (const [key, stated] of Object.entries(expected)) {
      if (key !== "verdict" && key !== "complete") assert.equal(canonical(boundary[key]), canonical(stated), key);
    }
  });
}

test("a budget-cut search reports what it left unrun", async () => {
  const cut = await boundarySearch("cut");
  const full = await boundarySearch("full");
  assert.ok(cut.boundary !== null && full.boundary !== null);
  // The cut search found the same eligible sets the full search ran, and says
  // that the budget left all but two of them unrun.
  assert.equal(cut.boundary.eligible, 9);
  assert.equal(full.boundary.attempted, 9);
  assert.deepStrictEqual([cut.boundary.attempted, cut.boundary.budget, cut.complete], [2, 7, false]);
  assert.equal(cut.verdict, "incomplete");
  // Negative control: a budget the search does not reach omits nothing.
  assert.deepStrictEqual([full.boundary.budget, full.boundary.stopped, full.complete], [0, 0, true]);
  const directory = temporary();
  try {
    reportExploration(cut, directory);
    const read = readExploration(join(directory, "explore.json"));
    assert.equal(canonical(read.document()), canonical(cut.document()));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a fault on an operation tried alone is never combined", async () => {
  // #72: the search tries every fault on stock by itself and extends no
  // candidate that holds one; the rest of the search still combines.
  const every = await boundarySearch("hold");
  const alone = await boundarySearch("hold-alone");
  assert.ok(every.boundary !== null && alone.boundary !== null);
  const combined = alone.candidates.filter((c) => c.faults.length > 1);
  assert.ok(combined.length > 0);
  assert.ok(!combined.some((c) => c.faults.some((f) => f.operation === "stock")));
  const single = (c: Candidate): string[] =>
    c.faults.length === 1 ? c.faults.map((f) => `${f.kind} ${f.operation} ${f.agent} ${f.invocation} ${f.ms} ${f.value}`) : [];
  const singles = every.candidates.flatMap(single);
  assert.deepStrictEqual(alone.candidates.flatMap(single), singles);
  assert.ok(singles.some((f) => f.split(" ")[1] === "stock"));
  assert.deepStrictEqual([alone.boundary.alone, alone.boundary.combined], [["stock"], 12]);
  // Negative control: the same search without it combines stock faults.
  assert.ok(every.candidates.some((c) => c.faults.length > 1 && c.faults.some((f) => f.operation === "stock")));
  assert.deepStrictEqual([every.boundary.alone, every.boundary.combined], [[], 0]);
});

test("only a v3alpha1 search tries registered operations alone", async () => {
  const plan = Experiment.load(join(ROOT, "experiments/attempts/inflight.json"));
  const old = Experiment.load(join(ROOT, "experiments/attempts/inflight-v1.json"));
  await assert.rejects(search(plan, "fixed", { alone: ["transfer"] }), /'transfer' is tried alone but not registered/);
  await assert.rejects(search(old, "fixed", { alone: ["refund"] }), /records the operations it tries alone/);
});

test("a search ends before its record outgrows what a reader reads", async () => {
  const full = await boundarySearch("full");
  assert.ok(full.boundary !== null);
  const whole = pythonJson(full.document(), "compact").length;
  const limit = SEARCH_LIMIT.bytes;
  const directory = temporary();
  try {
    // The search bounds its record from above: its fourteen counts may still
    // take nine digits each, false and incomplete are a byte longer than true
    // and violation, and the first entry of each list it filled has no comma.
    // Every runtime stops at the same candidate.
    SEARCH_LIMIT.bytes = whole + 14 * 9 + 2 + 3;
    assert.equal(canonical((await boundaryRun("full")).document()), canonical(full.document()));
    SEARCH_LIMIT.bytes = whole + 14 * 9 + 2 + 2;
    const last = await boundaryRun("full");
    assert.deepStrictEqual([last.candidates.length, last.boundary?.size], [8, 1]);
    SEARCH_LIMIT.bytes = Math.floor(whole / 2);
    const cut = await boundaryRun("full");
    assert.ok(cut.boundary !== null);
    // The search ran a candidate it could not record: that set and the ones
    // after it are omitted by size, not by the budget or a stop (#62).
    const count = cut.candidates.length;
    assert.ok(count > 0 && count < full.candidates.length);
    assert.equal(
      canonical(cut.document()["candidates"]),
      canonical((full.document()["candidates"] as unknown[]).slice(0, count)),
    );
    assert.deepStrictEqual([cut.complete, cut.verdict], [false, "incomplete"]);
    assert.deepStrictEqual([cut.boundary.budget, cut.boundary.stopped], [0, 0]);
    assert.equal(cut.boundary.size, full.boundary.attempted - count);
    assert.equal(cut.boundary.eligible, full.boundary.eligible);
    reportExploration(cut, directory);
    assert.ok(readFileSync(join(directory, "explore.json")).length <= Math.floor(whole / 2));
    const read = readExploration(join(directory, "explore.json"));
    assert.equal(canonical(read.document()), canonical(cut.document()));
  } finally {
    SEARCH_LIMIT.bytes = limit;
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a reader takes an exploration up to 128 MiB", async () => {
  // An explore.json is v3alpha1, so it may take what a v3alpha1 record may
  // (#74); spaces after it leave its JSON value unchanged.
  const full = await boundarySearch("full");
  const document = new TextEncoder().encode(pythonJson(full.document(), "compact"));
  const limit = 128 * 1024 * 1024;
  const padded = new Uint8Array(limit + 1).fill(0x20);
  padded.set(document);
  const directory = temporary();
  try {
    const path = join(directory, "explore.json");
    writeFileSync(path, padded.subarray(0, limit));
    assert.equal(canonical(readExploration(path).document()), canonical(full.document()));
    writeFileSync(path, padded);
    assert.throws(() => readExploration(path), (error: Error) => error.message === "Exploration too large");
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

/**
 * A search of trials that look looks(n) times and then tell, with failures
 * tolerated, for a definition whose fail on tell lasts.
 */
function lasting(looks: (n: number) => number, apiVersion = "perturb.dev/v3alpha1"): Promise<Exploration> {
  const plan = Experiment.parse({
    apiVersion,
    name: "lasting",
    target: "probe",
    hypothesis: "A failing tell is tolerated.",
    trials: 2,
    seed: 0,
    faults: [{ operation: "tell", kind: "fail", limit: 2 }],
    checks: [{ kind: "max", metric: "count", limit: 0 }],
  });
  return explore(
    plan,
    async (s) => {
      for (let i = 0; i < looks(s.number); i += 1) await tolerate(() => s.call("look", async () => undefined));
      await tolerate(() => s.call("tell", async () => undefined));
      return { count: 0 };
    },
    { target: "probe", operations: { look: "call", tell: "call" }, depth: 1 },
  );
}

test("a failure that lasts starts only where every arm made the call", async () => {
  // #76: tell is the second call of trial 1 and the third of trial 2, so the
  // search lists it without an ordinal and places the failure that lasts only
  // from a call every arm made at the same one.
  const varied = await lasting((n) => n);
  assert.deepEqual(
    varied.boundary?.calls.map((c) => [c.operation, c.invocation, c.ordinal]),
    [
      ["look", 1, 1],
      ["tell", 1, 0],
    ],
  );
  const placed = varied.candidates.flatMap((c) => c.faults);
  assert.ok(placed.some((f) => f.kind === "fail" && f.operation === "tell" && f.invocation === 1));
  assert.deepEqual(
    placed.filter((f) => f.invocation === null),
    [],
  );
  assert.equal(
    canonical(readExplorationDocument(JSON.parse(canonical(varied.document())) as JsonObject).document()),
    canonical(varied.document()),
  );
  // Negative control: when every arm tells second, the failure lasts from call 2.
  const steady = await lasting(() => 1);
  assert.deepEqual(
    steady.boundary?.calls.map((c) => c.ordinal),
    [1, 2],
  );
  assert.deepEqual(
    steady.candidates.flatMap((c) => c.faults).filter((f) => f.invocation === null),
    [new Fault("tell", "fail", "agent", null, null, 10000, 2, 256, 2)],
  );
  // A v1 search places only faults at one call, as before.
  const legacy = await lasting(() => 1, "perturb.dev/v1");
  assert.ok(legacy.candidates.length > 0);
  assert.ok(legacy.candidates.every((c) => c.faults.every((f) => f.invocation !== null)));
});

test("every trial's varied calls are read back", async () => {
  // Each trial's control makes one call as another agent, so the one frontier
  // lists three varied calls: more than budget + 1 times the calls an arm may
  // make, the bound before #62.
  const plan = Experiment.parse({
    apiVersion: "perturb.dev/v3alpha1",
    name: "varied",
    target: "probe",
    hypothesis: "Each trial calls as another agent.",
    trials: 3,
    seed: 0,
    max_calls: 1,
    faults: [{ operation: "tell", kind: "fail" }],
    checks: [{ kind: "max", metric: "count", limit: 0 }],
  });
  const found = await explore(
    plan,
    async (s) => {
      await s.call("tell", async () => undefined, { agent: `a${s.number}` });
      return { count: 0 };
    },
    { target: "probe", operations: { tell: "call" }, budget: 1 },
  );
  assert.deepStrictEqual(
    found.varied.map((v) => [v.agent, v.trials]),
    [
      ["a1", 1],
      ["a2", 1],
      ["a3", 1],
    ],
  );
  const directory = temporary();
  try {
    reportExploration(found, directory);
    const read = readExploration(join(directory, "explore.json"));
    assert.equal(canonical(read.document()["varied"]), canonical(found.document()["varied"]));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

/**
 * A definition of 32 permits checks over 24 roles with 64-character names, and
 * as many failure domains of 16 such operations: the largest definitions a
 * reader takes.
 */
function permits(scope: number, hypothesis: string, domains = 0): Experiment {
  const roles = Array.from({ length: 24 }, (_, i) => `r${String(i).padStart(2, "0")}`.padEnd(64, "x"));
  const kinds = ["grant", "consume", "revoke"];
  return Experiment.parse({
    apiVersion: "perturb.dev/v3alpha1",
    name: "permits",
    target: "probe",
    hypothesis,
    trials: 1,
    seed: 0,
    faults: [{ operation: "tell", kind: "fail" }],
    facts: roles.map((role) => ({ role })),
    checks: Array.from({ length: 32 }, (_, k) => ({
      kind: "permits",
      ...Object.fromEntries(
        kinds.map((kind, j) => [kind, Array.from({ length: 8 }, (_, i) => roles[(k + j * 8 + i) % 24])]),
      ),
      scope: ["subject", "value", "revision", "actor", "unit"].slice(0, scope),
    })),
    ...(domains > 0
      ? {
          domains: Object.fromEntries(
            Array.from({ length: domains }, (_, i) => [
              `d${i}`.padEnd(64, "d"),
              Array.from({ length: 16 }, (_, j) => `o${i}${String(j).padStart(2, "0")}`.padEnd(64, "y")),
            ]),
          ),
        }
      : {}),
  });
}

function tells(plan: Experiment, agent = "agent"): Promise<Exploration> {
  const operations: Record<string, "call"> = { tell: "call" };
  for (const domain of plan.domains) for (const operation of domain.operations) operations[operation] = "call";
  return explore(
    plan,
    async (s) => {
      await s.call("tell", async () => undefined, { agent });
      return {};
    },
    { target: "probe", operations },
  );
}

test("a finding past 64 KiB indented is written compact", async () => {
  const found = await tells(permits(5, "No role uses a permit it was not granted."));
  const finding = found.findings[0];
  assert.ok(finding !== undefined);
  assert.ok(pythonJson(finding.definition(), "indented").length > 65536);
  const directory = temporary();
  try {
    // run reads a definition of at most 64 KiB: the finding is written so that
    // run reads it back as the design that found the violation (#62).
    reportExploration(found, directory);
    const loaded = Experiment.load(join(directory, "finding-1.json"));
    assert.equal(canonical(loaded.definition()), canonical(finding.definition()));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a finding past 64 KiB even compact is refused", async () => {
  // The definition fits in 65,491 bytes; its finding adds an agent, an
  // invocation and a name suffix, and takes 65,591 even compact. Every runtime
  // derives it, and refuses it before any file is written (#62).
  const plan = permits(2, "h".repeat(256), 8);
  assert.equal(pythonJson(plan.definition(), "compact").length, 65491);
  const found = await tells(plan, "a".repeat(64));
  assert.deepStrictEqual(
    found.candidates.map((c) => c.verdict),
    ["violation", "violation"],
  );
  const directory = temporary();
  try {
    assert.throws(() => reportExploration(found, join(directory, "wide")), {
      message:
        "Finding 1 takes 65591 bytes even compact, and run reads a definition of at most 65,536; nothing was written",
    });
    assert.deepStrictEqual(readdirSync(directory), []);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
test("a v1 search records no boundary", async () => {
  const plan = Experiment.load(join(ROOT, "experiments/attempts/inflight-v1.json"));
  const found = await search(plan, "fixed", { depth: 1 });
  assert.equal(found.boundary, null);
  assert.ok(found.candidates.every((c) => c.exposed === 0));
  const document = found.document();
  assert.ok(!("boundary" in document));
  const candidates = document["candidates"] as JsonObject[];
  assert.ok(candidates.every((c) => !("exposed" in c)));
  // The refunds are made inside a gather, which only a v3alpha1 record states.
  const events = candidates.flatMap((c) =>
    (c["evidence"] as JsonObject[]).flatMap((row) => row["events"] as JsonObject[]),
  );
  assert.ok(events.length > 0 && events.every((e) => !("gather" in e)));
  const baseline = ((await boundarySearch("full")).document()["boundary"] as JsonObject)["baseline"] as JsonObject[];
  const stated = new Set(
    baseline.flatMap((row) => (row["events"] as JsonObject[]).filter((e) => e["gather"]).map((e) => e["name"])),
  );
  assert.deepStrictEqual([...stated], ["refund"]);
});

// A third-party adapter needs nothing but the public port (#34).

/** The injections of the call in flight, which the handler appends to. */
let flight: FaultContext[] | null = null;

const GARBLE = {
  garble: phased("response", async (context) => {
    if (flight === null) return "fail";
    flight.push(context);
    return "continue";
  }),
};

/** An adapter for a text source, written as a third party would write it. */
class Garbler {
  private readonly port: Port;

  constructor(
    session: Session,
    private readonly offers: Iterable<string> = ["garble"],
  ) {
    this.port = new Port(session);
  }

  async lookup(source: () => Promise<string>): Promise<string> {
    const injected: FaultContext[] = [];
    flight = injected;
    let text: string;
    try {
      text = await this.port.call("lookup", source, { offers: this.offers });
    } finally {
      flight = null;
    }
    for (const context of injected) {
      const garbled = [...text].reverse().join("");
      this.port.expose(context.attempt, context.rule, garbled !== text);
      text = garbled;
    }
    return text;
  }
}

function portPlan(faults: unknown[], version = "perturb.dev/v3alpha1", trials = 1): Experiment {
  return Experiment.parse(
    {
      apiVersion: version,
      name: "port",
      target: "port",
      hypothesis: "The agent notices a garbled answer.",
      trials,
      seed: 0,
      faults,
      checks: [{ kind: "max", metric: "garbled", limit: 0 }],
    },
    { custom: new Set(Object.keys(GARBLE)) },
  );
}

function portScenario(answer: string, offers: Iterable<string> = ["garble"]): Scenario {
  return async (session) => {
    const text = await new Garbler(session, offers).lookup(async () => answer);
    return { garbled: Number(text !== answer) };
  };
}

test("a port adapter reports what its effect did", async () => {
  for (const [answer, exposure, outcome] of [
    ["refund 42", "applied", "Failed"],
    // Negative control: a palindrome is unchanged, so the fault was not exercised.
    ["level", "ineffective", "Not Exercised"],
  ] as const) {
    const result = await run(portPlan([{ operation: "lookup", kind: "garble" }]), portScenario(answer), {
      target: "port",
      operations: { lookup: "call" },
      interventions: GARBLE,
    });
    const treated = result.results[1];
    assert.ok(treated !== undefined);
    assert.deepStrictEqual(
      [treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure), treated.outcome],
      [[exposure], outcome],
    );
  }
});

test("exploration tries what a port adapter offers", async () => {
  const kinds = async (offers: Iterable<string>): Promise<Map<string, string>> => {
    const found = await explore(portPlan([{ operation: "lookup", kind: "fail" }], undefined, 2), portScenario("refund 42", offers), {
      target: "port",
      operations: { lookup: "call" },
      interventions: GARBLE,
      depth: 1,
    });
    return new Map(found.candidates.map((c) => [c.faults[0]?.kind as string, c.verdict]));
  };
  assert.equal((await kinds(["garble"])).get("garble"), "violation");
  // Negative control: a kind the adapter does not offer is not tried there.
  assert.ok(!(await kinds([])).has("garble"));
});

test("a search registers at most 64 custom kinds, each a label", async () => {
  // Its record lists every registered kind, and readers accept at most 64.
  let calls = 0;
  const inner = portScenario("refund 42", []);
  const scenario: Scenario = async (session) => {
    calls += 1;
    return inner(session);
  };
  const search = (kinds: string[]): Promise<Exploration> =>
    explore(portPlan([{ operation: "lookup", kind: "fail" }]), scenario, {
      target: "port",
      operations: { lookup: "call" },
      interventions: Object.fromEntries(kinds.map((k) => [k, GARBLE.garble])),
      depth: 1,
    });
  const found = await search(Array.from({ length: 64 }, (_, i) => `k${i}`));
  const directory = temporary();
  try {
    reportExploration(found, directory);
    assert.equal(canonical(readExploration(join(directory, "explore.json")).document()), canonical(found.document()));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
  calls = 0;
  await assert.rejects(search(Array.from({ length: 65 }, (_, i) => `k${i}`)), /at most 64 custom kinds/);
  await assert.rejects(search(["k0", "not a label"]), ValidationError);
  assert.equal(calls, 0);
});

test("a kind without a handler is not offered", async () => {
  // The adapter cannot apply a kind the experiment registers no handler for,
  // so the call does not offer it and the search lists only what it can try.
  const found = await explore(
    portPlan([{ operation: "lookup", kind: "fail" }], undefined, 2),
    portScenario("refund 42", ["smudge", "garble"]),
    { target: "port", operations: { lookup: "call" }, interventions: GARBLE, depth: 1 },
  );
  assert.deepStrictEqual(found.boundary?.calls.map((c) => c.offers), [["garble"]]);
});

test("a kind is offered at a call only when every arm offers it there", async () => {
  const found = await explore(
    portPlan([{ operation: "lookup", kind: "fail" }], undefined, 2),
    async (session) => {
      const text = await new Garbler(session, session.number === 1 ? ["garble"] : []).lookup(async () => "refund 42");
      return { garbled: Number(text !== "refund 42") };
    },
    { target: "port", operations: { lookup: "call" }, interventions: GARBLE, depth: 1 },
  );
  assert.deepStrictEqual(found.boundary?.calls.map((c) => c.offers), [[]]);
  assert.ok(!found.candidates.some((c) => c.faults.some((f) => f.kind === "garble")));
});

async function garbledTwice(answer: string, version?: string): Promise<Exploration> {
  return explore(
    portPlan([{ operation: "lookup", kind: "fail" }], version, 2),
    async (session) => {
      const garbler = new Garbler(session);
      await tolerate(() => garbler.lookup(async () => answer));
      const text = await garbler.lookup(async () => answer);
      return { garbled: Number(text !== answer) };
    },
    { target: "port", operations: { lookup: "call" }, interventions: GARBLE, depth: 2 },
  );
}

test("exploration counts what each rule did", async () => {
  const found = await garbledTwice("level");
  const by = new Map(found.candidates.map((c) => [c.faults.map((f) => `${f.kind} ${f.invocation}`).join(", "), c]));
  assert.deepStrictEqual(by.get("fail 1, garble 2")?.exposures, [new Exposure(2), new Exposure(0, 2)]);
  assert.deepStrictEqual(by.get("garble 1")?.exposures, [new Exposure(0, 2)]);
  const candidates = found.document()["candidates"] as JsonObject[];
  assert.ok(candidates.every((c) => (c["exposures"] as unknown[]).length === (c["faults"] as unknown[]).length));
  // Negative control: a v1 search records no exposure.
  const old = await garbledTwice("level", "perturb.dev/v1");
  assert.ok(old.candidates.every((c) => c.exposures.length === 0));
  assert.ok((old.document()["candidates"] as JsonObject[]).every((c) => !("exposures" in c)));
});

async function portControl(scenario: Scenario): Promise<string> {
  const result = await run(portPlan([{ operation: "lookup", kind: "fail" }]), scenario, {
    target: "port",
    operations: { lookup: "call" },
    interventions: GARBLE,
  });
  return result.results.filter((row) => row.arm === "control").map((row) => row.outcome)[0] as string;
}

for (const [report, outcome] of [
  [true, "Infrastructure Error"],
  [false, "Passed"],
] as const) {
  test(`a defect reported through the port ends the arm (reported ${report})`, async () => {
    const result = await portControl(async (session) => {
      const port = new Port(session);
      await port.call("lookup", async () => {
        try {
          throw new Error("unparseable reply");
        } catch (error) {
          // A framework that swallows the error cannot hide a reported defect.
          if (report) port.defect(error);
        }
        return "refund 42";
      });
      return { garbled: 0 };
    });
    assert.equal(result, outcome);
  });
}

for (const [offers, outcome] of [
  ["garble", "Infrastructure Error"],
  [["garble"], "Passed"],
] as const) {
  test(`a port needs a collection of offers (${JSON.stringify(offers)})`, async () => {
    const result = await portControl(async (session) => {
      await new Port(session).call("lookup", async () => "refund 42", { offers });
      return { garbled: 0 };
    });
    assert.equal(result, outcome);
  });
}

test("a port needs a session", () => {
  assert.throws(() => new Port({} as Session), TypeError);
});

test("session.instrument makes each call of a function an operation", async () => {
  const result = await run(
    definition([{ operation: "tell", kind: "fail" }], [{ kind: "require", event: "told" }]),
    async (s) => {
      const tell = s.instrument("tell", async (text: string) => text.length);
      try {
        await tell("hello");
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
      }
      s.mark("told");
      return { length: 0 };
    },
    { target: "probe", operations: { tell: "call" } },
  );
  assert.deepStrictEqual(
    result.results.map((row) => row.events.map((e) => `${e.kind} ${e.name}`)),
    [
      ["call tell", "mark told"],
      ["call tell", "inject fail", "mark told"],
    ],
  );
});
