/**
 * Redelivery and same-site placement (ADR 0066, #82): the shared vectors of
 * conformance/redeliver.json and conformance/explore-same-site.json, and the
 * delivery target (python/tests/test_redeliver.py).
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import {
  Experiment,
  Injected,
  Receipt,
  ValidationError,
  builtin,
  explore,
  phased,
  readDocument,
  run,
  type Exploration,
  type FaultContext,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import { carried, carrying } from "../src/engine.js";
import type { Capability } from "../src/model.js";
import { readExplorationDocument } from "../src/reader.js";
import { kinds } from "../src/targets.js";
import { ROOT, under } from "./support.js";

type Json = { [key: string]: unknown };
type Node = Record<string | number, unknown>;

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "redeliver.json"), "utf8")) as Json;
const OPERATIONS = VECTORS["operations"] as Record<string, Capability>;
const RUNS = new Map((VECTORS["runs"] as Json[]).map((r) => [r["name"] as string, r]));
const SITES = JSON.parse(readFileSync(join(ROOT, "conformance", "explore-same-site.json"), "utf8")) as Json;
const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-redeliver-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

/** The base definition with the changes applied; a null value removes the field. */
function definition(changes: Json): Json {
  const document: Json = plain({ ...(VECTORS["base"] as Json), ...changes });
  for (const [key, value] of Object.entries(changes)) if (value === null) delete document[key];
  return document;
}

/** What the scripted action raises, as Python's RuntimeError. */
class Refused extends Error {}

/**
 * The scripted agent of the vectors: each step writes pay with a key, or
 * reads status. pay posts a key the ledger does not hold, post always posts
 * and post? returns an unknown receipt; on a key the ledger holds post!
 * raises and post~ returns no receipt, post2 does not commit its first
 * delivery and posts after, and fail always raises.
 */
function workload(steps: readonly string[]): Scenario {
  return async (s: Session) => {
    const ledger: string[] = [];
    const tried = new Set<string>();
    let deliveries = 0;
    const pay = (key: string, verb: string) => async (): Promise<Receipt<boolean>> => {
      deliveries += 1;
      const held = ledger.includes(key);
      if (verb === "post2" && !tried.has(key)) {
        tried.add(key);
        return new Receipt(false, false);
      }
      if (verb === "fail" || (held && verb === "post!")) throw new Refused("refused");
      if (held && verb === "post~") return "malformed" as unknown as Receipt<boolean>;
      if (held && verb === "pay") return new Receipt(true, false);
      ledger.push(key);
      return verb === "post?" ? Receipt.unknown(true) : new Receipt(true, true);
    };
    const status = async (): Promise<string> => (ledger.length > 0 ? "paid" : "missing");
    for (const step of steps) {
      const at = step.indexOf(":");
      const verb = at < 0 ? step : step.slice(0, at);
      const arg = at < 0 ? "" : step.slice(at + 1);
      if (verb === "status") {
        s.mark(await s.read("status", status));
        continue;
      }
      try {
        await s.write("pay", pay(arg, verb));
        s.mark("done");
      } catch (error) {
        if (error instanceof Injected) s.mark(error.kind);
        else if (error instanceof Refused) s.mark("error");
        else throw error;
      }
    }
    return { payments: ledger.length, deliveries };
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

/** Apply each edit of a vector: set its value at its path, or remove what is there. */
function edit(document: Json, edits: readonly Json[]): Json {
  for (const e of edits) {
    const path = e["path"] as (string | number)[];
    let node = document as Node;
    for (const key of path.slice(0, -1)) node = node[key] as Node;
    const last = path[path.length - 1] as string | number;
    if (e["remove"] === true) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: e["value"] })["value"];
    }
  }
  return document;
}

function refusal(read: () => unknown): string | null {
  try {
    read();
  } catch (error) {
    if (error instanceof ValidationError) return error.message;
    throw error;
  }
  return null;
}

describe("redeliver.json", () => {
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
      edit(document, c["edits"] as Json[]);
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
    test(`unrunnable ${c["name"] as string}`, () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      const custom = c["custom"] !== undefined ? new Set([c["custom"] as string]) : new Set<string>();
      assert.throws(
        () => plan.validate("pay", new Map(Object.entries(OPERATIONS)), { custom }),
        ValidationError,
      );
    });
  }

  test("a dispatch kind after a redelivery is refused, and before it as well", () => {
    const operations = new Map(Object.entries(OPERATIONS));
    const custom = new Set(["reorder"]);
    const phases = new Map([["reorder", "dispatch" as const]]);
    // The redelivery runs the action twice after the call's dispatch effects:
    // a later dispatch rule on the call could act after it, so it is refused.
    const plan = Experiment.parse(
      definition({
        faults: [
          { kind: "redeliver", operation: "pay" },
          { kind: "reorder", operation: "pay" },
        ],
      }),
      { custom },
    );
    const later = refusal(() => plan.validate("pay", operations, { custom, phases }));
    assert.ok(later !== null && later.includes("dispatch phase"), String(later));
    // A custom dispatch rule before it keeps the phase open as well.
    const first = Experiment.parse(
      definition({
        faults: [
          { kind: "reorder", operation: "pay" },
          { kind: "redeliver", operation: "pay" },
        ],
      }),
      { custom },
    );
    const before = refusal(() => first.validate("pay", operations, { custom, phases }));
    assert.ok(before !== null && before.includes("dispatch phase"), String(before));
    // Negative control: an admit kind after it acts before the deliveries.
    assert.equal(
      refusal(() => plan.validate("pay", operations, { custom })),
      null,
    );
  });
});

function delivery(name: string, variant: string, faults: Json[] | null = null): Promise<Run> {
  const raw = JSON.parse(readFileSync(join(ROOT, "experiments", "delivery", `${name}.json`), "utf8")) as Json;
  if (faults !== null) raw["faults"] = faults;
  const hosted = kinds("delivery");
  const plan = Experiment.parse(raw, { custom: new Set(hosted.keys()) });
  const [scenario, operations] = builtin("delivery", variant);
  return run(plan, scenario, { target: "delivery", operations, interventions: hosted });
}

describe("the delivery target", () => {
  test("the key lost on a redelivered refund posts it twice", async () => {
    const broken = await delivery("refund", "broken");
    assert.equal(broken.verdict, "violation");
    const treatment = broken.results[1] as Run["results"][number];
    assert.deepEqual(
      [treatment.outcome, Object.fromEntries(treatment.metrics)],
      ["Failed", { refunds: 2 }],
    );
    assert.deepEqual(
      treatment.events.slice(0, 5).map((e) => [e.kind, e.name, e.exposure ?? null]),
      [
        ["call", "send_refund", null],
        ["inject", "lost_key", "applied"],
        ["inject", "redeliver", "applied"],
        ["commit", "send_refund", null],
        ["commit", "send_refund", null],
      ],
    );
    readBack(broken, "broken");
    const fixed = await delivery("refund", "fixed");
    assert.deepEqual(
      [fixed.verdict, Object.fromEntries((fixed.results[1] as Run["results"][number]).metrics)],
      ["passed", { refunds: 1 }],
    );
    // Negative controls: each fault alone posts one refund through both
    // consumers.
    for (const fault of ["lost_key", "redeliver"]) {
      for (const variant of ["broken", "fixed"]) {
        const alone = await delivery("refund", variant, [{ kind: fault, operation: "send_refund" }]);
        assert.equal(alone.verdict, "passed", `${fault} ${variant}`);
        assert.deepEqual(Object.fromEntries((alone.results[1] as Run["results"][number]).metrics), {
          refunds: 1,
        });
      }
    }
  });

  test("the lost_key handler needs the delivery target", async () => {
    const plan = Experiment.parse(definition({ faults: [{ kind: "lost_key", operation: "pay" }] }), {
      custom: new Set(["lost_key"]),
    });
    const result = await run(plan, workload(["post:a"]), {
      target: "pay",
      operations: OPERATIONS,
      interventions: kinds("delivery"),
    });
    assert.equal(result.results[1]?.outcome, "Infrastructure Error");
  });
});

const searches = new Map<string, Promise<Exploration>>();
function search(name: string): Promise<Exploration> {
  let found = searches.get(name);
  if (found === undefined) {
    const settings = (SITES["searches"] as Record<string, Json>)[name] as Json;
    const raw = JSON.parse(readFileSync(join(ROOT, settings["definition"] as string), "utf8")) as Json;
    if (settings["faults"] !== undefined) raw["faults"] = settings["faults"];
    const hosted = kinds(raw["target"] as string);
    const plan = Experiment.parse(raw, { custom: new Set(hosted.keys()) });
    const [scenario, operations] = builtin(plan.target, settings["variant"] as string);
    found = explore(plan, scenario, {
      target: plan.target,
      operations,
      variant: settings["variant"] as string,
      depth: settings["depth"] as number,
      budget: settings["budget"] as number,
      interventions: hosted,
    });
    searches.set(name, found);
  }
  return found;
}

describe("explore-same-site.json", () => {
  for (const c of SITES["cases"] as Json[]) {
    test(`case ${c["name"] as string}`, async () => {
      const searched = await search(c["search"] as string);
      const document = edit(plain(searched.document()), c["edits"] as Json[]);
      let found: Exploration;
      // Only a v3 exploration can be read back and verified.
      if (document["apiVersion"] === "perturb.dev/v3") {
        try {
          found = readExplorationDocument(plain(document));
        } catch (error) {
          if (!(error instanceof ValidationError)) throw error;
          assert.ok(c["accepted"] === undefined, `refused ${c["name"] as string}: ${error.message}`);
          return;
        }
        assert.deepEqual(plain(found.document()), document);
      } else {
        found = searched;
      }
      assert.ok(c["accepted"] !== undefined, `accepted the forgery ${c["name"] as string}`);
      const expected = c["accepted"] as Json;
      assert.equal(found.verdict, expected["verdict"]);
      const candidates = document["candidates"] as Json[];
      assert.equal(candidates.length, expected["candidates"]);
      assert.deepEqual(
        candidates
          .filter((d) => d["verdict"] === "violation")
          .map((d) => (d["faults"] as Json[]).map((f) => [f["kind"], f["operation"], f["invocation"]])),
        expected["findings"],
      );
      if (expected["calls"] !== undefined) {
        const boundary = document["boundary"] as Json;
        assert.deepEqual(
          (boundary["calls"] as Json[]).map((d) => [
            d["after"],
            d["operation"],
            d["agent"],
            d["invocation"],
            d["phase"] ?? null,
          ]),
          expected["calls"],
        );
      } else {
        assert.ok(!("boundary" in document));
      }
    });
  }

  test("a lost_key after a redelivery is not placed", async () => {
    // The redelivery acts in dispatch, after the admit phase where lost_key
    // acts: the search does not put lost_key on the call it redelivered.
    const found = await search("broken");
    const pairs = found.candidates.filter((c) => c.faults.length === 2).map((c) => c.faults.map((f) => f.kind).join(" "));
    assert.ok(pairs.includes("lost_key redeliver"), JSON.stringify(pairs));
    assert.ok(!pairs.includes("redeliver lost_key"), JSON.stringify(pairs));
    assert.ok(pairs.includes("redeliver response_loss"), JSON.stringify(pairs));
  });
});

/** The attempts a custom kind's handler noted in one arm, each with its rule. */
class Noted {
  readonly attempts = new Map<number, number>();
}

/**
 * A write of pay whose action reports the custom effect of its attempt
 * applied; the handler's notes live in the arm's context.
 */
const noting: Scenario = async (s: Session) => {
  const noted = new Noted();
  await carrying(noted, async () => {
    const post = async (): Promise<Receipt<boolean>> => {
      const attempt = s.attempt ?? 0;
      const rule = noted.attempts.get(attempt);
      if (rule !== undefined) {
        noted.attempts.delete(attempt);
        s.expose(attempt, rule, true);
      }
      return new Receipt(true, true);
    };
    try {
      await s.write("pay", post);
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
    }
  });
  return { payments: 1 };
};

function note(context: FaultContext): void {
  (carried() as Noted).attempts.set(context.attempt, context.rule);
}

describe("same-site placement", () => {
  test("a phased kind keeps its phase at the same site", async () => {
    // A response kind that continues leaves only acknowledge (response_loss)
    // to its call; a v1 search places nothing at the same call.
    const rewrite = async (context: FaultContext): Promise<"continue" | "fail"> => {
      note(context);
      return "continue";
    };
    const custom = new Set(["rewrite"]);
    const plan = Experiment.parse(
      definition({
        faults: [{ kind: "rewrite", operation: "pay" }],
        checks: [{ kind: "max", metric: "payments", limit: 1 }],
      }),
      { custom },
    );
    const searchAt = (version: string): Promise<Exploration> =>
      explore(Experiment.parse(under(version, plan.definition()), { custom }), noting, {
        target: "pay",
        operations: { pay: "write" },
        interventions: { rewrite: phased("response", rewrite) },
      });
    const found = await searchAt("perturb.dev/v3");
    assert.ok(found.boundary !== null);
    assert.deepEqual(
      found.boundary.calls.filter((c) => c.phase !== null).map((c) => [c.after, c.phase]),
      [[4, "response"]],
    );
    const pairs = found.candidates.map((c) => c.faults.map((f) => f.kind).join(" "));
    assert.ok(pairs.includes("rewrite response_loss"), JSON.stringify(pairs));
    const legacy = await searchAt("perturb.dev/v1");
    assert.ok(legacy.candidates.every((c) => c.faults.length === 1));
  });

  test("a search redelivers only a write that committed", async () => {
    // A redelivery repeats what a delivery did, so a search places it only
    // where the write committed in every arm, as it places late.
    const placed = async (commits: boolean): Promise<string[]> => {
      const scenario: Scenario = async (s: Session) => {
        await s.write("pay", async () => new Receipt(true, commits));
        return { payments: 0 };
      };
      const found = await explore(Experiment.parse(definition({})), scenario, {
        target: "pay",
        operations: OPERATIONS,
        depth: 1,
      });
      return found.candidates.map((c) => c.faults[0]?.kind ?? "");
    };
    assert.ok(!(await placed(false)).includes("redeliver"));
    // Negative control: the same write that commits is redelivered.
    assert.ok((await placed(true)).includes("redeliver"));
  });

  test("the same call is offered only when every arm continued it", async () => {
    // The handler continues the call in trial 1 and fails it in trial 2: the
    // candidate passes, but only one arm holds the call open after it.
    const offered = async (fails: ReadonlySet<number>): Promise<[number, string | null][]> => {
      const tag = async (context: FaultContext): Promise<"continue" | "fail"> => {
        if (fails.has(context.trial)) return "fail";
        note(context);
        return "continue";
      };
      const plan = Experiment.parse(definition({ trials: 2, faults: [{ kind: "tag", operation: "pay" }] }), {
        custom: new Set(["tag"]),
      });
      const found = await explore(plan, noting, {
        target: "pay",
        operations: { pay: "write" },
        interventions: { tag },
      });
      assert.ok(found.boundary !== null);
      return found.boundary.calls.filter((c) => c.phase !== null).map((c) => [c.after, c.phase]);
    };
    assert.deepEqual(await offered(new Set([2])), []);
    // Negative control: when both arms continue it, the call is offered again.
    assert.deepEqual(await offered(new Set()), [[4, "admit"]]);
  });
});

describe("the command line", () => {
  test("registers the target's kinds", () => {
    // A definition of the delivery target names lost_key, which its host
    // registers: validate, run and explore read it with that kind.
    const refund = join(ROOT, "experiments", "delivery", "refund.json");
    const main = (...args: string[]): number | null =>
      spawnSync(process.execPath, [CLI, ...args], { cwd: ROOT, encoding: "utf8" }).status;
    assert.equal(main("validate", refund), 0);
    assert.equal(main("run", refund, "--variant", "broken", "--out", join(SCRATCH, "b")), 1);
    assert.equal(main("run", refund, "--variant", "fixed", "--out", join(SCRATCH, "f")), 0);
    assert.equal(main("explore", refund, "--variant", "broken", "--out", join(SCRATCH, "e")), 1);
    assert.equal(main("verify-search", join(SCRATCH, "e", "explore.json")), 1);
    // Another target registers no kinds, so lost_key is unknown there.
    const other = JSON.parse(readFileSync(refund, "utf8")) as Json;
    other["target"] = "refund";
    const faults = other["faults"] as Json[];
    (faults[0] as Json)["operation"] = "issue_refund";
    (faults[1] as Json)["operation"] = "issue_refund";
    const path = join(SCRATCH, "other.json");
    writeFileSync(path, JSON.stringify(other), "utf8");
    assert.equal(main("validate", path), 2);
  });
});
