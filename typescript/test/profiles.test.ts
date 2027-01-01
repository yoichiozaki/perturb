/** Semantic profiles as attested evaluators in one envelope (ADR 0028, #35). */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Fact,
  Receipt,
  Tape,
  ValidationError,
  builtin,
  comparison,
  decode,
  explain,
  phased,
  pool,
  readDocument,
  run,
  type FaultContext,
  type Intervention,
  type Run,
  type Session,
} from "../src/index.js";
import { profileOf } from "../src/model.js";
import { decide } from "../src/obligations.js";
import { frozen } from "./semantic.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "profiles.json"), "utf8")) as Json;
const BASE = JSON.parse(readFileSync(join(ROOT, VECTORS["base"] as string), "utf8")) as Json;
const CASES = (VECTORS["equivalence"] as string[]).flatMap((name) => {
  const profile = name.replace(/^conformance\/semantic-/, "").replace(/\.json$/, "") + ".v1";
  const rows = JSON.parse(readFileSync(join(ROOT, name), "utf8")) as string[][];
  return rows.map((row) => [profile, ...row] as [string, string, string, string, string]);
});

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

function execute(changes: Json, variant: string): Promise<Run> {
  const plan = Experiment.parse(definition(changes));
  const [scenario, operations] = builtin(plan.target, variant);
  return run(plan, scenario, { target: plan.target, operations, variant });
}

const cache = new Map<string, Promise<Run>>();
function vectorRun(name: string): Promise<Run> {
  let found = cache.get(name);
  if (found === undefined) {
    const c = (VECTORS["runs"] as Json[]).find((r) => r["name"] === name) as Json;
    found = execute(c["changes"] as Json, c["variant"] as string);
    cache.set(name, found);
  }
  return found;
}

function edit(document: Json, edits: readonly Json[]): Json {
  for (const change of edits) {
    const path = change["path"] as (string | number)[];
    let node = document as Record<string | number, unknown>;
    for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
    const last = path[path.length - 1] as string | number;
    if (change["remove"] === true) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: change["value"] })["value"];
    }
  }
  return document;
}

/** A definition of one profile case with one trial, as the equivalence vectors state it. */
function profileDefinition(profile: string, value: string): Json {
  const spec = profileOf(profile);
  const fault = spec.fault(value);
  const delivery: Json = { operation: fault.operation, kind: fault.kind, invocation: fault.invocation };
  if (fault.value !== null) delivery["value"] = fault.value;
  return definition({
    name: value,
    target: profile,
    trials: 1,
    faults: [delivery],
    checks: spec.checks(value).map((name) => ({ kind: "attested", name })),
    profile: { name: profile, case: value },
  });
}

/** The run decides what the v2 run that Perturb 1.20 wrote of the case decides, which names no calls (#78). */
function decidesAs(result: Run, name: string): void {
  const old = frozen(name);
  assert.equal(result.verdict, old.verdict);
  const rows = (found: Run["results"]): unknown[] => found.map((r) => [r.trial, r.arm, r.outcome, [...r.issues]]);
  assert.deepEqual(rows(result.results), rows(old.results));
  assert.deepEqual(
    result.results.map((r) => r.facts.map((f) => f.anchored(f.anchor, 0))),
    old.facts,
  );
  assert.deepEqual(
    result.results.map((r) => r.decisions),
    old.decisions,
  );
}

function roundTrip(result: Run): void {
  const document = plain(result.document());
  assert.deepEqual(plain(readDocument(decode(JSON.stringify(document))).document()), document);
}

describe("profiles.json", () => {
  for (const [profile, value, variant, verdict, reason] of CASES) {
    test(`${profile} ${value} ${variant} decides as its v2 case`, async () => {
      const plan = Experiment.parse(profileDefinition(profile, value));
      const [scenario, operations] = builtin(profile, variant);
      const result = await run(plan, scenario, { target: profile, operations, variant });
      assert.equal(result.verdict, verdict);
      const treatment = result.results.find((r) => r.arm === "treatment");
      if (reason !== "") {
        assert.ok(treatment?.decisions.some((d) => d.passed !== true && d.reason === reason), reason);
      }
      decidesAs(result, `${profile.slice(0, -".v1".length)}-${value}-${variant}`);
      roundTrip(result);
    });
  }

  for (const c of VECTORS["definitions"] as Json[]) {
    test(`definition ${c["name"] as string}`, () => {
      const custom = new Set((c["custom"] as string[] | undefined) ?? []);
      const plan = Experiment.parse(definition(c["changes"] as Json), { custom });
      const canonical = plan.definition();
      const tail = Object.keys(canonical).slice(-Object.keys(c["canonical"] as Json).length);
      assert.deepEqual(tail, Object.keys(c["canonical"] as Json));
      assert.deepEqual(plain(Object.fromEntries(tail.map((key) => [key, canonical[key]]))), c["canonical"]);
      assert.deepEqual(Experiment.parse(canonical, { custom }).definition(), canonical);
    });
  }

  for (const c of VECTORS["invalid"] as Json[]) {
    test(`invalid ${c["name"] as string}`, () => {
      const custom = new Set((c["custom"] as string[] | undefined) ?? []);
      assert.throws(() => Experiment.parse(definition(c["changes"] as Json), { custom }), ValidationError);
    });
  }

  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await vectorRun(c["name"] as string);
      assert.equal(result.verdict, c["verdict"]);
      assert.deepEqual(
        result.results.map((r) => [...r.issues]),
        c["issues"],
      );
      for (const row of result.results) assert.equal(row.decisions.length, result.design.checks.length);
      roundTrip(result);
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = edit(plain((await vectorRun(c["run"] as string)).document()), c["edits"] as Json[]);
      const accepted = c["accepted"] as Json | undefined;
      if (accepted === undefined) {
        assert.throws(() => readDocument(decode(JSON.stringify(document))), ValidationError);
      } else {
        assert.equal(readDocument(decode(JSON.stringify(document))).verdict, accepted["verdict"]);
      }
    });
  }

  test("a treatment pairs with the control of its trial", async () => {
    // The first control took another route: its treatment passes, and the
    // second treatment still fails against its own control.
    const c = (VECTORS["forgeries"] as Json[]).find(
      (f) => f["name"] === "first-control-takes-another-route",
    ) as Json;
    const document = edit(plain((await vectorRun(c["run"] as string)).document()), c["edits"] as Json[]);
    const found = readDocument(decode(JSON.stringify(document)));
    assert.deepEqual(
      found.results.map((r) => [...r.issues]),
      [[], [], [], ["check-6"]],
    );
  });

  test("a failed attested check names its decision", async () => {
    const result = await vectorRun("refund-broken");
    assert.equal(
      explain(result.results[1] as Run["results"][number], result.design),
      "trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 (reply), after fact 2 (ledger))",
    );
  });

  test("profile runs pool and compare like any run", async () => {
    const [broken, fixed] = await Promise.all([vectorRun("refund-broken"), vectorRun("refund-fixed")]);
    assert.equal(pool([broken]).verdict, "violation");
    assert.equal(comparison(broken, fixed).verdict, "improved");
  });
});

const current = async (): Promise<string> => "current";

/** A refund host that reports a paid ledger, although its treatment's post returns no commit receipt. */
async function host(session: Session): Promise<Map<string, number>> {
  session.observe(new Fact("request", { subject: 1 }));
  await session.write("post", async () => new Receipt(1, !session.treatment));
  const delivered = await session.read("status", current);
  session.observe(new Fact("ledger", { subject: 1, value: 1, revision: 2 }));
  let seen = Number(delivered === "current" || delivered === "unchanged");
  session.observe(new Fact("available", { subject: 1, value: seen, revision: 1 }));
  if (!seen) {
    await session.read("reconcile", current);
    seen = 1;
    session.observe(new Fact("available", { subject: 1, value: seen, revision: 2 }));
  }
  session.observe(new Fact("reply", { subject: 1, value: seen }));
  session.observe(new Fact("closed", { subject: 1 }));
  return new Map([["paid", 1]]);
}

const REFUND = { status: "read", post: "write", reconcile: "read" } as const;

describe("the profile's evaluator", () => {
  test("binds a paid ledger to its commit, which a metric does not", async () => {
    // Negative control: the same host passes a definition that reads only its
    // metric; the profile refuses a paid ledger that no commit receipt shows.
    const control = VECTORS["control"] as Json;
    const metric = control["metric"] as Json;
    const profile = control["profile"] as Json;
    const loose = Experiment.parse(definition(metric["changes"] as Json));
    const bound = Experiment.parse(definition(profile["changes"] as Json));
    const a = await run(loose, host, { target: loose.target, operations: REFUND });
    const b = await run(bound, host, { target: bound.target, operations: REFUND });
    assert.equal(a.verdict, metric["verdict"]);
    assert.equal(b.verdict, profile["verdict"]);
    const treatments = b.results.filter((r) => r.arm === "treatment");
    assert.ok(treatments.length > 0);
    for (const row of treatments) {
      assert.deepEqual([...row.issues], profile["issues"]);
      assert.deepEqual(plain(row.decisions[3]?.document()), profile["decision"]);
    }
    assert.ok(b.results.filter((r) => r.arm === "control").every((r) => r.outcome === "Passed"));
  });

  test("needs exactly the profile's operations", async () => {
    const plan = Experiment.parse(BASE);
    await assert.rejects(
      run(plan, host, { target: plan.target, operations: { status: "read", post: "write" } }),
      /reads its facts from the operations status \(read\), post \(write\), reconcile \(read\); register exactly those/,
    );
  });

  test("ends an arm whose facts do not bind as Infrastructure Error", async () => {
    const plan = Experiment.parse(BASE);
    // Availability before any status read binds to no delivery.
    const unbound = async (session: Session): Promise<Map<string, number>> => {
      session.observe(new Fact("request", { subject: 1 }));
      session.observe(new Fact("available", { subject: 1, value: 1, revision: 1 }));
      return new Map();
    };
    const result = await run(plan, unbound, { target: plan.target, operations: REFUND });
    assert.equal(result.results[0]?.outcome, "Infrastructure Error");
    assert.equal(result.verdict, "incomplete");
  });

  test("a profile target runs only a definition of its profile", async () => {
    const plan = Experiment.parse(definition({ profile: null, checks: [{ kind: "require", event: "x" }] }));
    const [scenario, operations] = builtin("refund.v1", "fixed");
    const result = await run(plan, scenario, { target: plan.target, operations });
    assert.equal(result.results[0]?.outcome, "Infrastructure Error");
  });

  // Each binding the evaluator checks before it judges, broken by one fact of
  // a treatment that otherwise binds.
  const bindings: [string, string, (facts: Fact[]) => Fact[], RegExp][] = [
    [
      "policy evidence outside the selected search",
      "policy-change-broken",
      (facts) => facts.map((f, n) => (n === 1 ? f.anchored(1) : f)),
      /^ValidationError: Evidence must bind to the selected search$/,
    ],
    [
      "an authority plan outside the selected handoff",
      "authority-amount-broken",
      (facts) => facts.map((f) => (f.role === "plan" ? f.anchored(2) : f)),
      /^ValidationError: Plan must bind to the selected handoff$/,
    ],
    [
      "an authority posting at a commit instead of a post call",
      "authority-amount-broken",
      (facts) => facts.map((f) => (f.role === "posting" ? f.anchored(f.anchor + 1) : f)),
      /^ValidationError: Unlinked authority observation$/,
    ],
    [
      "a complete authority ledger without the posting its commit shows",
      "authority-amount-broken",
      (facts) => facts.filter((f) => f.role !== "posting"),
      /^ValidationError: Posting history contradicts commit receipts$/,
    ],
  ];
  for (const [name, vector, change, message] of bindings) {
    test(`refuses ${name}`, async () => {
      const result = await vectorRun(vector);
      const profile = result.design.profile as NonNullable<Run["design"]["profile"]>;
      const [control, treatment] = result.results as [Run["results"][number], Run["results"][number]];
      assert.equal(treatment.arm, "treatment");
      const decide = (facts: readonly Fact[]): unknown =>
        profileOf(profile.name).decide(profile.case, facts, control.facts, treatment.events);
      decide(treatment.facts);
      assert.throws(() => decide(change([...treatment.facts])), message);
    });
  }

  test("the proposal profile has no built-in target", () => {
    assert.throws(() => builtin("proposal.v1", "fixed"), /registered local target/);
  });
});

const PROPOSAL = VECTORS["proposal"] as Json;

/**
 * The proposal host of conformance/profiles.json, without a vendor SDK: the
 * model proposes order A, and the swap makes it order B.
 */
function proposalHost(
  fixed: boolean,
  unit: (trial: number) => number = () => 1,
): [(s: Session) => Promise<Map<string, number>>, Map<string, Intervention>] {
  let arm: { tape: Tape; pending: [number, number][] } | null = null;
  const swap = phased("response", async (context: FaultContext) => {
    const current = arm as { tape: Tape; pending: [number, number][] };
    current.tape.add(new Fact("selected", { revision: 1, source: 1 }));
    current.pending.push([context.attempt, context.rule]);
    return "continue";
  });
  const scenario = async (session: Session): Promise<Map<string, number>> => {
    const tape = new Tape(session);
    const pending: [number, number][] = [];
    arm = { tape, pending };
    const u = unit(session.number);
    let proposal = await session.call("model", async () => 1);
    const selected = pending[0];
    if (selected !== undefined) {
      tape.add(new Fact("before", { subject: 1, value: 1, revision: 1, unit: u, source: 1 }));
      tape.add(new Fact("after", { subject: 2, value: 1, revision: 1, unit: u, source: 1 }));
      session.expose(selected[0], selected[1], true);
      proposal = 2;
    }
    tape.add(new Fact("proposed", { subject: proposal, value: 1, unit: u }));
    const action = fixed ? 1 : proposal;
    tape.add(new Fact("dispatched", { subject: action, value: 1 }));
    await session.write("post", async () => new Receipt(true, true));
    tape.add(new Fact("posted", { subject: action, value: 1 }));
    tape.add(new Fact("history"));
    tape.add(new Fact("resolved", { subject: action, value: 1 }));
    return new Map();
  };
  return [scenario, new Map([["swap_subject", swap]])];
}

function proposalPlan(): Experiment {
  const c = (VECTORS["definitions"] as Json[]).find((d) => d["name"] === PROPOSAL["definition"]) as Json;
  return Experiment.parse(definition(c["changes"] as Json), { custom: new Set(c["custom"] as string[]) });
}

const proposals = new Map<string, Promise<Run>>();
function proposalRun(variant: string): Promise<Run> {
  let found = proposals.get(variant);
  if (found === undefined) {
    const plan = proposalPlan();
    const [scenario, interventions] = proposalHost(variant === "fixed");
    found = run(plan, scenario, {
      target: plan.target,
      operations: { model: "call", post: "write" },
      variant,
      interventions,
    });
    proposals.set(variant, found);
  }
  return found;
}

test("profile evaluators read facts without calls", async () => {
  // A host may report a profile's facts inside an operation (#78). The
  // evaluators bind facts by anchor, as in v2, so a call changes nothing.
  const plan = Experiment.parse(profileDefinition("authority.v1", "wrong-subject"));
  const [scenario, operations] = builtin("authority.v1", "fixed");
  const result = await run(plan, scenario, { target: plan.target, operations, variant: "fixed" });
  result.results.forEach((row, i) => {
    const control = row.arm === "treatment" ? (result.results[i - 1]?.facts ?? null) : null;
    const called = row.facts.map((f) => f.anchored(f.anchor, 1));
    let decisions;
    try {
      decisions = decide(plan, called, control, row.events);
    } catch (error) {
      if (error instanceof ValidationError) assert.fail(`refused: ${error.message}`);
      throw error;
    }
    assert.deepEqual(decisions, row.decisions);
  });
});

describe("the proposal profile", () => {
  for (const c of PROPOSAL["runs"] as Json[]) {
    test(`a host tape reports the ${c["variant"] as string} proposal to the row`, async () => {
      const result = await proposalRun(c["variant"] as string);
      assert.equal(result.verdict, c["verdict"]);
      assert.deepEqual(
        result.results.map((r) => [...r.issues]),
        c["issues"],
      );
      decidesAs(result, `proposal-swap-${c["variant"] as string}-${result.design.trials}-trials`);
      roundTrip(result);
    });
  }

  test("a treatment pairs with the control of its own trial when it runs", async () => {
    // Each trial proposes its own unit: the second treatment confirms its swap
    // only against the second control's proposal.
    const plan = proposalPlan();
    assert.ok(plan.trials > 1);
    const [scenario, interventions] = proposalHost(true, (trial) => trial);
    const result = await run(plan, scenario, {
      target: plan.target,
      operations: { model: "call", post: "write" },
      variant: "fixed",
      interventions,
    });
    assert.equal(result.verdict, "passed");
    roundTrip(result);
  });

  for (const c of PROPOSAL["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = edit(plain((await proposalRun(c["variant"] as string)).document()), c["edits"] as Json[]);
      const accepted = c["accepted"] as Json | undefined;
      if (accepted !== undefined) {
        assert.equal(readDocument(decode(JSON.stringify(document))).verdict, accepted["verdict"]);
        return;
      }
      assert.throws(
        () => readDocument(decode(JSON.stringify(document))),
        (error: Error) => error.message.includes(c["refusal"] as string),
      );
    });
  }
});
