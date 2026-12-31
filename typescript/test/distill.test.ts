/** A failed treatment becomes a payload-free script; replay verifies the tool decisions (#86). */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { after, test } from "node:test";

import {
  Experiment,
  Injected,
  Receipt,
  V3,
  VERSION,
  ValidationError,
  distill,
  evaluate,
  explore,
  readDocument,
  run,
  type Capability,
  type RecordedTurn,
} from "../src/index.js";
import { ROOT } from "./support.js";

type Json = Record<string, unknown>;
const vectors = JSON.parse(readFileSync(join(ROOT, "conformance", "distill.json"), "utf8")) as {
  record: string;
  trial: number;
  passingTrial: number;
  outOfRangeTrials: number[];
  script: unknown;
  faults: unknown[];
  scripts: { name: string; value: unknown; accepted: boolean }[];
};
const live = join(ROOT, vectors.record);
const folder = join(ROOT, "typescript", "dist", `distill-${process.pid}`);
mkdirSync(folder);
after(() => rmSync(folder, { recursive: true, force: true }));

function perturb(...args: string[]) {
  const cli = join(ROOT, "typescript", "dist", "src", "cli.js");
  return spawnSync(process.execPath, [cli, ...args], { cwd: folder, encoding: "utf8" });
}

function save(name: string, doc: Json): string {
  const path = join(folder, name);
  writeFileSync(path, JSON.stringify(doc));
  return path;
}

const base = {
  apiVersion: V3,
  name: "refund",
  target: "agent",
  hypothesis: "PrivatePromptMarker",
  trials: 1,
  seed: 0,
  faults: [{ operation: "issue_refund", kind: "response_loss" }],
  checks: [{ kind: "max", metric: "refunds", limit: 1 }],
};
const operations = new Map<string, Capability>([
  ["model", "call"],
  ["lookup_order", "call"],
  ["refund_status", "call"],
  ["issue_refund", "write"],
]);

test("distill the archived double refund, without overwriting an existing definition", () => {
  const path = join(folder, "offline.json");
  const args = ["distill", live, "--trial", String(vectors.trial), "--out", path];
  const result = perturb(...args);
  assert.equal(result.status, 0, result.stderr);
  const text = readFileSync(path, "utf8");
  const doc = JSON.parse(text);
  assert.equal(doc.apiVersion, V3);
  assert.equal(doc.trials, 1);
  assert.equal(doc.hypothesis, "redacted");
  assert.equal(doc.sampling, "scripted");
  assert.deepEqual(doc.script, vectors.script);
  assert.deepEqual(doc.faults, vectors.faults);
  assert.ok(!("manifest" in doc));
  assert.equal(text, `${JSON.stringify(doc, null, 2)}\n`);
  assert.deepEqual(Object.keys(doc), Object.keys(doc).sort());
  assert.deepEqual(Object.keys(doc.faults[0]), Object.keys(doc.faults[0]).sort());
  assert.equal(perturb(...args).status, 2);
  assert.equal(readFileSync(path, "utf8"), text);
});

test("no output for an absent or passing trial, invalid arguments or an unverified record", () => {
  const path = join(folder, "absent.json");
  const tampered = JSON.parse(readFileSync(live, "utf8"));
  tampered.results[0].outcome = "Failed";
  for (const args of [
    ...[vectors.passingTrial, ...vectors.outOfRangeTrials, "+3", "1.5"].map((n) => [live, "--trial", String(n)]),
    [live],
    [live, "--trial=3", "--model", "bad name"],
    [live, "--trial=3", "--trial=3"],
    [save("tampered.json", tampered), "--trial=3"],
  ]) {
    assert.equal(perturb("distill", ...args, "--out", path).status, 2, args.join(" "));
    assert.equal(existsSync(path), false);
  }
  assert.equal(perturb("distill", live, "--trial=3").status, 2);
});

test("distill help states the required options and the optional model operation", () => {
  const help = perturb("distill", "--help");
  assert.equal(help.status, 0);
  assert.match(help.stdout, /compare-search,distill}/);
  assert.ok(help.stdout.includes("distill PATH --trial N --out FILE [--model OP]"));
});

test("text can end one exchange before the host asks for another decision", () => {
  const path = join(ROOT, "integrations/agents/results/python/gpt-6-luna/model-outage/broken/run.json");
  const plan = distill(path, 10);
  assert.deepEqual(plan.script?.turns, [
    ["lookup_order", "refund_status"], ["issue_refund"], [], ["lookup_order"], ["issue_refund"], [],
  ]);
  assert.deepEqual(plan.faults.map((fault) => fault.invocation), [4, 5, 6]);
});

for (const item of vectors.scripts) {
  test(`recorded script: ${item.name}`, () => {
    const parse = () => Experiment.parse({ ...base, script: item.value });
    if (!item.accepted) return assert.throws(parse, ValidationError);
    const plan = parse();
    plan.validate(base.target, operations);
    assert.deepEqual(plan.withHypothesis("redacted").definition()["script"], item.value);
  });
}

test("scripts are v3 only, bounded and bound to registered operations", () => {
  const script = { operation: "model", turns: [["lookup_order"], []] };
  assert.throws(() => Experiment.parse({ ...base, apiVersion: VERSION, script }), ValidationError);
  for (const turns of [
    Array(257).fill(["lookup_order"]),
    [Array(17).fill("lookup_order")],
    [{ unordered: Array(17).fill("lookup_order") }],
    [{ unordered: [] }],
  ]) {
    assert.throws(() => Experiment.parse({ ...base, script: { ...script, turns } }), ValidationError);
  }
  for (const [operation, turns] of [
    ["unregistered", [[]]],
    ["model", [["unregistered"]]],
    ["model", [{ unordered: ["unregistered"] }]],
  ]) {
    const plan = Experiment.parse({ ...base, script: { operation, turns } });
    assert.throws(() => plan.validate(base.target, operations), ValidationError);
  }
});

test("a decided Inconclusive treatment can include one tool from a multi-member gather", async () => {
  const result = await run(Experiment.parse(base), async (s) => {
    await s.call("model", async () => undefined);
    await s.gather(
      () => s.call("lookup_order", async () => undefined),
      async () => undefined,
    );
    await s.call("model", async () => undefined);
    try {
      await s.write("issue_refund", async () => new Receipt("paid", true));
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      return {};
    }
    return { refunds: 1 };
  }, { target: base.target, operations });
  const path = save("singleton.json", result.document());
  assert.equal(result.results[1]!.outcome, "Inconclusive");
  assert.deepEqual(distill(path, 1).script?.turns[0], { unordered: ["lookup_order"] });
});

test("TypeScript cannot run or explore a script without the recorded adapter", async () => {
  const plan = Experiment.parse({ ...base, script: { operation: "model", turns: [[]] } });
  let started = false;
  const scenario = () => {
    started = true;
    return { refunds: 1 };
  };
  const options = { target: base.target, operations };
  await assert.rejects(run(plan, scenario, options), /recorded script/);
  await assert.rejects(explore(plan, scenario, options), /recorded script/);
  assert.equal(started, false);
  const path = save("unsupported.json", { ...base, target: "refund", script: { operation: "lookup", turns: [[]] } });
  const dry = perturb("run", path, "--dry-run");
  assert.equal(dry.status, 2);
  assert.match(dry.stderr, /recorded script/);
});

test("distill only answered calls, exact agent invocations and applied effects, never private text", async () => {
  const plan = Experiment.parse({
    ...base,
    sampling: "independent",
    tolerance: 1000,
    faults: [
      { operation: "ask", kind: "fail", after: "ready" },
      { operation: "ask", kind: "delay", after: "ready", invocation: 2, ms: 1 },
      { operation: "status", kind: "replace", value: "missing" },
    ],
  });
  const record = await run(plan, async (s) => {
    const ask = (agent: string) => s.call("ask", async () => "PrivateModelReplyMarker", { agent });
    const ledger = ["initial"];
    await ask("other");
    s.note("provider_error");
    await ask("planner");
    s.note("provider_error");
    s.mark("ready");
    try {
      await ask("planner");
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
    }
    await ask("planner");
    const [status] = await s.gather(
      () => s.read("status", async () => "paid"),
      () => s.call("lookup", async () => "PrivateToolReplyMarker"),
    );
    if (status === "missing") ledger.push("duplicate");
    await ask("planner");
    return { refunds: ledger.length };
  }, {
    target: base.target,
    operations: { ask: "call", model: "call", status: "read", lookup: "call" },
    manifest: { note: "PrivateManifestMarker" },
  });
  const path = save("custom.json", record.document());
  assert.throws(() => distill(path, 1), /no answered model request/);
  const result = perturb("distill", "--model=ask", path, "--trial=1", "--out=custom-offline.json");
  assert.equal(result.status, 0, result.stderr);
  const text = readFileSync(join(folder, "custom-offline.json"), "utf8");
  assert.doesNotMatch(text, /Private|manifest|tolerance|confidence/);
  const doc = JSON.parse(text);
  assert.deepEqual(doc.script, { operation: "ask", turns: [{ unordered: ["lookup", "status"] }, []] });
  assert.deepEqual(doc.faults, [
    { operation: "ask", agent: "planner", invocation: 2, kind: "fail" },
    { operation: "ask", agent: "planner", invocation: 3, kind: "delay", ms: 1 },
    { operation: "status", agent: "agent", invocation: 1, kind: "replace", value: "missing" },
  ]);
});

test("a failed check cannot rescue a missed or ineffective rule or an unrepresentable fault list", async () => {
  for (const [n, kind] of [[16, ""], [17, ""], [1, "fail"], [1, "defer"]] as const) {
    const faults: Json[] = [{ operation: "model", kind: "fail", limit: n }];
    if (kind) faults.push({ operation: "lookup_order", kind });
    const plan = Experiment.parse({ ...base, faults, checks: [{ kind: "max", metric: "errors", limit: 0 }] });
    const record = await run(plan, async (s) => {
      let errors = 0;
      if (kind === "defer") await s.call("lookup_order", async () => undefined);
      for (let i = 0; i <= n; i += 1) {
        try {
          await s.call("model", async () => undefined);
        } catch (error) {
          if (!(error instanceof Injected)) throw error;
          errors += 1;
        }
      }
      return { errors };
    }, { target: base.target, operations });
    const path = save(`effects-${n}-${kind}.json`, record.document());
    if (n === 16) assert.equal(distill(path, 1).faults.length, 16);
    else assert.throws(() => distill(path, 1), ValidationError);
  }
});

test("an unhandled fault or call cap is not a decision, even with a successful model turn", async () => {
  const plan = Experiment.parse({
    ...base,
    max_calls: 3,
    checks: [{ kind: "calls", operation: "model", max: 1 }],
  });
  for (const terminal of ["unhandled", "exhausted"]) {
    const result = await run(plan, async (s) => {
      const ask = () => s.call("model", async () => undefined);
      await ask();
      try {
        await s.write("issue_refund", async () => new Receipt("paid", true));
      } catch (error) {
        if (!(error instanceof Injected) || terminal === "unhandled") throw error;
        await ask();
        await ask();
      }
      return {};
    }, { target: base.target, operations });
    assert.equal(result.results[1]!.issues.at(-1), terminal);
    const path = save(`${terminal}.json`, result.document());
    assert.throws(() => distill(path, 1), ValidationError);
  }
});

/** A real duplicate commit after the first refund lost its reply, or an idempotent retry. */
async function refund(broken: boolean, askAgain = true): Promise<Json> {
  const result = await run(Experiment.parse(base), async (s) => {
    const ledger = new Set<string>();
    const issue = (id: string) => s.write("issue_refund", async () => {
      const fresh = !ledger.has(id);
      ledger.add(id);
      return new Receipt("paid", fresh);
    });
    const ask = () => s.call("model", async () => undefined);
    await ask();
    await s.call("lookup_order", async () => undefined);
    await s.call("refund_status", async () => undefined);
    try {
      await issue("original");
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      await issue(broken ? "duplicate" : "original");
      if (askAgain) await ask();
    }
    return { refunds: ledger.size };
  }, { target: base.target, operations });
  assert.equal(result.results[1]!.metrics.get("refunds"), broken ? 2 : 1);
  return result.document();
}

function attach(record: Json, turns: RecordedTurn[]): Json {
  (record["design"] as Json)["script"] = { operation: "model", turns };
  return (record["results"] as Json[])[1]!;
}

test("replay checks subsequences and unordered multiplicities only on the next request", async () => {
  const rec = await refund(false);
  for (const turns of [
    [["lookup_order", "issue_refund"], []],
    [{ unordered: ["issue_refund", "issue_refund", "lookup_order"] }, []],
  ]) {
    const row = attach(rec, turns);
    assert.equal(readDocument(rec).verdict, "passed");
    row["issues"] = ["diverged"];
    row["outcome"] = "Inconclusive";
    rec["verdict"] = "incomplete";
    assert.throws(() => readDocument(rec), ValidationError);
    row["issues"] = [];
    row["outcome"] = "Passed";
    rec["verdict"] = "passed";
  }
  const stopped = await refund(false, false);
  attach(stopped, [["issue_refund", "lookup_order"], []]);
  assert.equal(readDocument(stopped).verdict, "passed");
  attach(stopped, [["not_registered"], []]);
  assert.throws(() => readDocument(stopped), ValidationError);
});

test("a missing, reordered or extra decision cannot pass, but a duplicate refund still fails", async () => {
  for (const turns of [
    [["issue_refund", "lookup_order"], []],
    [{ unordered: ["issue_refund", "issue_refund", "issue_refund"] }, []],
    [["lookup_order"]],
  ]) {
    const rec = await refund(false);
    const row = attach(rec, turns);
    assert.throws(() => readDocument(rec), ValidationError);
    row["issues"] = ["diverged"];
    row["outcome"] = "Inconclusive";
    rec["verdict"] = "incomplete";
    assert.equal(readDocument(rec).verdict, "incomplete");
  }
  const broken = await refund(true);
  const row = attach(broken, [["issue_refund", "lookup_order"], []]);
  assert.throws(() => readDocument(broken), ValidationError);
  row["issues"] = ["check-1", "diverged"];
  const verified = readDocument(broken);
  assert.equal(verified.verdict, "violation");
  const treatment = verified.results[1]!;
  assert.deepEqual(evaluate(verified.design, treatment.events, treatment.metrics, { treatment: true }), [
    "Failed", ["check-1", "diverged"],
  ]);
});
