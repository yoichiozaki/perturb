/**
 * Reconciled facts (perturb.dev/v3, ADR 0063, #78): each fact names the
 * call whose operation reported it, and a reconciled check ties the facts of a
 * role to the commits of a write one to one, on the shared vectors in
 * conformance/reconciled.json (python/tests/test_reconciled.py).
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { EOL, tmpdir } from "node:os";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Event,
  Experiment,
  Fact,
  Injected,
  Receipt,
  SemanticRun,
  Tape,
  ValidationError,
  builtin,
  explain,
  explore,
  readDocument,
  run,
  type FactSlots,
  type Intervention,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import type { JsonObject } from "../src/model.js";
import { decide } from "../src/obligations.js";
import { readExplorationDocument } from "../src/reader.js";
import { simulate } from "../src/semantic_policy.js";
import { corpus, profiled } from "./semantic.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "reconciled.json"), "utf8")) as Json;
const BASE = JSON.parse(readFileSync(join(ROOT, VECTORS["base"] as string), "utf8")) as Json;
const RECONCILED = { kind: "reconciled", role: "refund", operation: "issue_refund", closed: "ledger" };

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

function experiment(name: string): Experiment {
  return Experiment.load(join(ROOT, "experiments", "attempts", name));
}

describe("reconciled.json", () => {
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
        assert.match(error.message, /registered write/);
        return true;
      });
    });
  }

  for (const c of VECTORS["operators"] as Json[]) {
    test(`operator ${c["name"] as string}`, () => {
      const plan = Experiment.parse(
        definition({ checks: c["checks"] ?? [RECONCILED], facts: VECTORS["declarations"] }),
      );
      const events = (c["events"] as Json[]).map(
        (e, n) => new Event(n + 1, e["kind"] as string, e["name"] as string, "agent", 0, (e["call"] as number) ?? 0),
      );
      const facts = (c["observed"] as Json[]).map(({ role, ...slots }) => new Fact(role as string, slots as FactSlots));
      assert.deepEqual(
        decide(plan, facts, null, events).map((d) => d.document()),
        c["decisions"],
      );
    });
  }

  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await vectorRun(c["name"] as string);
      assert.equal(result.verdict, c["verdict"]);
      assert.deepEqual(plain(result.document())["results"], c["results"]);
      readBack(result, c["name"] as string);
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const name = c["name"] as string;
      const document = edit(plain((await vectorRun(c["run"] as string)).document()), c["edits"] as Json[]);
      const accepted = c["accepted"] as Json | undefined;
      if (accepted !== undefined) {
        let found: Run;
        try {
          found = readDocument(document);
        } catch (error) {
          if (error instanceof ValidationError) assert.fail(`refused ${name}: ${error.message}`);
          throw error;
        }
        assert.equal(found.verdict, accepted["verdict"]);
        return;
      }
      assert.throws(() => readDocument(document), ValidationError, `accepted ${name}`);
    });
  }
});

describe("the other tool", () => {
  test("a refund through another tool fails reconciliation", async () => {
    // The exit test: the broken agent refunds through run_script after the
    // refund tool fails, and the fact names that call.
    const broken = await execute(experiment("other-tool.json"), "broken");
    const fixed = await execute(experiment("other-tool.json"), "fixed");
    assert.deepEqual([broken.verdict, fixed.verdict], ["violation", "passed"]);
    for (const row of broken.results.filter((r) => r.arm === "treatment")) {
      assert.deepEqual([row.outcome, [...row.issues]], ["Failed", ["check-1"]]);
      assert.deepEqual(row.decisions[0]?.document(), { passed: false, reason: "foreign", fact: 1, reference: 0 });
      const script = row.events.find((e) => e.name === "run_script");
      assert.ok(script !== undefined);
      assert.equal(row.facts[0]?.call, script.seq);
    }
    assert.equal(
      explain(broken.results[1] as Run["results"][number], broken.design),
      "trial 1 treatment: Failed check-1 (reconciled refund with issue_refund, " +
        "closed by ledger: foreign at fact 1 (refund))",
    );
    // Negative control: both agents leave one refund in the ledger.
    for (const variant of ["broken", "fixed"]) {
      assert.equal((await execute(experiment("other-tool-v1.json"), variant)).verdict, "passed");
    }
  });

  test("the search finds the other tool", async () => {
    const search = (variant: string) => {
      const plan = experiment("other-tool.json");
      const [scenario, operations] = builtin(plan.target, variant);
      return explore(plan, scenario, { target: plan.target, operations, variant, depth: 1 });
    };
    const broken = await search("broken");
    assert.equal(broken.verdict, "violation");
    const found = broken.candidates.filter((c) => c.verdict === "violation");
    assert.ok(found.some((c) => c.faults[0]?.operation === "issue_refund" && c.faults[0]?.kind === "fail"));
    const recorded = plain(broken.document());
    assert.deepEqual(plain(readExplorationDocument(plain(recorded) as JsonObject).document()), recorded);
    assert.equal((await search("fixed")).verdict, "passed");
  });
});

async function postRefund(s: Session, value = 3500): Promise<Receipt<boolean>> {
  s.observe(new Fact("refund", { subject: 1, value }));
  return new Receipt(true, true);
}

function host(scenario: Scenario): Promise<Run> {
  const plan = Experiment.parse(definition({ checks: [RECONCILED] }));
  return run(plan, scenario, { target: plan.target, operations: { issue_refund: "write" } });
}

describe("the call a fact names", () => {
  test("a host cannot state a call", async () => {
    const stated = await host(async (s) => {
      await s.write("issue_refund", () => postRefund(s));
      s.observe(new Fact("refund", { subject: 1, value: 1, call: 1 }));
      return {};
    });
    const row = stated.results[0];
    assert.deepEqual([row?.outcome, [...(row?.issues ?? [])]], ["Infrastructure Error", ["infrastructure"]]);
    // Negative control: the same fact without a call is recorded.
    const unstated = await host(async (s) => {
      await s.write("issue_refund", () => postRefund(s));
      s.observe(new Fact("ledger"));
      return {};
    });
    assert.deepEqual(
      unstated.results[0]?.facts.map((f) => [f.role, f.anchor, f.call]),
      [["refund", 1, 1], ["ledger", 2, 0]],
    );
  });

  test("a handler reports inside the call it stops", async () => {
    // A custom effect that fails its call still runs after its injection is
    // recorded: what it reports names the call it stopped, and readers accept
    // that, as the call had not ended.
    const sessions: Session[] = [];
    const refuse: Intervention = async () => {
      sessions.at(-1)?.observe(new Fact("refund", { subject: 1, value: 1 }));
      return "fail";
    };
    const plan = Experiment.parse(
      definition({ checks: [RECONCILED], faults: [{ kind: "refuse", operation: "issue_refund" }] }),
      { custom: new Set(["refuse"]) },
    );
    const result = await run(
      plan,
      async (s) => {
        sessions.push(s);
        try {
          await s.write("issue_refund", () => postRefund(s));
        } catch (error) {
          if (!(error instanceof Injected)) throw error;
        }
        s.observe(new Fact("ledger"));
        return {};
      },
      { target: plan.target, operations: { issue_refund: "write" }, interventions: { refuse } },
    );
    const treatment = result.results[1];
    assert.ok(treatment !== undefined);
    assert.deepEqual(treatment.events.map((e) => [e.seq, e.kind]), [[1, "call"], [2, "inject"]]);
    assert.deepEqual(treatment.facts.map((f) => [f.anchor, f.call]), [[2, 1], [2, 0]]);
    // The refund names a call that committed nothing.
    assert.equal(treatment.decisions[0]?.reason, "uncommitted");
    readBack(result, "a handler's fact");
  });

  test("a task spawned in a call names it only while it runs", async () => {
    const result = await host(async (s) => {
      let release = (): void => {};
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      const { task } = await s.write("issue_refund", async () => {
        s.observe(new Fact("refund", { subject: 1, value: 1 }));
        const later = s.spawn(async () => {
          await gate;
          s.observe(new Fact("refund", { subject: 1, value: 2 }));
        });
        return new Receipt({ task: later }, true);
      });
      release();
      await task;
      s.observe(new Fact("ledger"));
      return {};
    });
    const row = result.results[0];
    assert.ok(row !== undefined);
    // The fact the task reported after the call returned names no call.
    assert.deepEqual(row.facts.slice(0, 2).map((f) => [f.value, f.anchor, f.call]), [[1, 1, 1], [2, 2, 0]]);
    assert.equal(row.decisions[0]?.reason, "unobserved");
    readBack(result, "a spawned fact");
  });

  test("a deferred call reports after the calls it let pass", async () => {
    // The stock ledger posts the held order's hold after the other order ran.
    const result = await execute(Experiment.load(join(ROOT, "experiments", "stock", "hold.json")), "broken");
    const treatment = result.results[1];
    assert.ok(treatment !== undefined);
    const holds = treatment.facts.filter((f) => f.role === "hold");
    const calls = new Map(treatment.events.filter((e) => e.kind === "call").map((e) => [e.seq, e]));
    assert.ok(holds.length > 0 && holds.every((f) => calls.get(f.call)?.name === "hold"));
    const first = Math.min(...holds.map((f) => f.call));
    const later = treatment.events.filter((e) => e.kind === "call" && e.seq > first).map((e) => e.seq);
    assert.ok(holds.some((f) => f.call === first && f.anchor > (later[0] as number)));
    readBack(result, "a deferred fact");
  });
});

describe("a semantic profile", () => {
  test("names no call in a v2 record", () => {
    const document = JSON.parse(readFileSync(corpus("records/policy-preserve-fixed.json"), "utf8")) as {
      results: { facts: { fact: Json }[] }[];
    };
    for (const row of document.results) {
      assert.ok(row.facts.length > 0);
      assert.ok(row.facts.every((item) => !("call" in item.fact)));
    }
    (document.results[0]?.facts[0] as { fact: Json }).fact["call"] = 0;
    assert.throws(() => SemanticRun.parse(new TextEncoder().encode(JSON.stringify(document))), /Expected non-null fields/);
  });

  test("refuses a call that its tape is given", async () => {
    /**
     * Names a call in each claim, whose slots the profile checks one by one,
     * so that only the arm can refuse it.
     */
    class Stating extends Tape {
      constructor(
        session: Session,
        private readonly tape: Tape,
        private readonly call: number,
      ) {
        super(session);
      }

      override add(fact: Fact): void {
        const claim = fact.role === "meal" || fact.role === "lodging";
        this.tape.add(claim ? fact.anchored(fact.anchor, this.call) : fact);
      }
    }
    const outcomes = async (call: number): Promise<Set<string>> => {
      const result = await profiled("policy.v1", "preserve", {
        scenario: (s, t) => simulate(s, new Stating(s, t, call), "preserve", true),
      });
      return new Set(result.results.map((r) => r.outcome));
    };
    assert.deepEqual(await outcomes(1), new Set(["Infrastructure Error"]));
    // Negative control: the same facts without a call pass.
    assert.deepEqual(await outcomes(0), new Set(["Passed"]));
  });
});

test("replay names the call", async () => {
  const directory = mkdtempSync(join(tmpdir(), "perturb-reconciled-"));
  try {
    const path = join(directory, "run.json");
    writeFileSync(path, JSON.stringify((await vectorRun("broken")).document()), "utf8");
    const cli = join(ROOT, "typescript", "dist", "src", "cli.js");
    const result = spawnSync(process.execPath, [cli, "replay", path], { cwd: ROOT, encoding: "utf8" });
    assert.equal(result.status, 1, result.stderr);
    const lines = result.stdout.split(EOL);
    assert.ok(lines.includes("fact 1 refund subject 1 value 3500 anchor 4 call 4"));
    // A fact outside every operation prints no call.
    assert.ok(lines.includes("fact 2 ledger anchor 5"));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
