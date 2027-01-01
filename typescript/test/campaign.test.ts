import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { linkSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { after, test } from "node:test";

import { run, type Scenario } from "../src/engine.js";
import { Experiment, ValidationError } from "../src/model.js";
import { planCampaign, readCampaign, readRecord, verifyCampaign } from "../src/reader.js";
import { claimCampaign, pool, reportCampaign } from "../src/report.js";
import { builtin } from "../src/targets.js";
import { ROOT } from "./support.js";

const folder = join(ROOT, "typescript", "dist", `campaign-${process.pid}`);
mkdirSync(folder);
after(() => rmSync(folder, { recursive: true, force: true }));
const definition = join(ROOT, "experiments", "outage", "outage.json");
const outage = Experiment.load(definition);
const system = { id: "system", revision: "r1" };
const dataset = { id: "cases", version: "1" };
const manifest = {
  campaign: outage.name, task: "refund", replicate: "1", system: system.id, revision: system.revision, dataset: "cases@1",
};
const fixtures = JSON.parse(readFileSync(join(ROOT, "conformance", "campaign.json"), "utf8")) as
  Record<"valid" | "invalid", { name: string; plan: unknown }[]>;
for (const { name, plan } of fixtures.valid) {
  test(`campaign plan accepts ${name}`, () => assert.deepEqual(readCampaign(plan), plan));
}
for (const { name, plan } of fixtures.invalid) {
  test(`campaign plan refuses ${name}`, () => assert.throws(() => readCampaign(plan), ValidationError));
}

let sequence = 0;
function save(value: unknown): string {
  const path = join(folder, `${++sequence}.json`);
  writeFileSync(path, JSON.stringify(value));
  return path;
}

function cli(code: number, ...args: string[]): string[] {
  const command = join(ROOT, "typescript", "dist", "src", "cli.js");
  const result = spawnSync(process.execPath, [command, ...args], { cwd: folder, encoding: "utf8" });
  assert.equal(result.status, code, result.stderr + result.stdout);
  return result.stdout.trimEnd().split(/\r?\n/);
}

function plan(design = outage) {
  return planCampaign(design, ["refund"], 1, system, dataset);
}

async function record(
  design = outage,
  labels: Record<string, string> = {},
  options: { variant?: string; scenario?: Scenario; stop?: () => boolean } = {},
): Promise<string> {
  const variant = options.variant ?? "fixed";
  const [scenario, operations] = builtin("outage", variant);
  const receipt = await run(design, options.scenario ?? scenario, {
    target: "outage", operations, variant, manifest: { ...manifest, ...labels }, stop: options.stop ?? (() => false),
  });
  return save(receipt.document());
}

test("planning expands aliases in input order, canonicalizes the design and refuses overflow", () => {
  const output = join(folder, "planned.json");
  const args = [
    "plan-campaign", definition, "--task", "z", "--task", "1-a", "--replicates", "2",
    "--system", "system", "--revision", "r1", "--dataset", "cases", "--version", "1", "--out", output,
  ];
  cli(0, ...args);
  const text = readFileSync(output, "utf8");
  const result = readCampaign(JSON.parse(text));
  assert.equal(JSON.stringify(result), text);
  assert.equal(result.definition, "sha256:f396fc53c03f21b420298bae7f049f0725172fcd810649742821c5b20383fe83");
  assert.deepEqual(result.cells.filter((cell) => cell.trial === 1), [
    { task: "z", replicate: 1, seed: 1, trial: 1 },
    { task: "z", replicate: 2, seed: 2, trial: 1 },
    { task: "1-a", replicate: 1, seed: 3, trial: 1 },
    { task: "1-a", replicate: 2, seed: 4, trial: 1 },
  ]);
  cli(2, ...args);
  assert.throws(() => planCampaign(outage.withSeed(1000000), ["a"], 2, system, dataset), ValidationError);
  assert.throws(() => planCampaign(outage, ["a", "b"], 1000, system, dataset), ValidationError);
  assert.throws(() => plan(Experiment.load(join(ROOT, "experiments", "refund.json"))), ValidationError);
  const alias = "x".repeat(63);
  const large = planCampaign(outage.derive({ trials: 1 }), ["a", "b"], 1000, system, { id: alias, version: alias });
  assert.equal(large.cells.length, 2000);
  assert.throws(
    () => planCampaign(outage, ["a"], 1, system, { id: "x".repeat(64), version: "1" }),
    ValidationError,
  );
});

test("the outage ledger fails four broken treatments and needs 59 clean treatments to pass", async () => {
  for (const [trials, variant, code, failed] of [
    [59, "broken", 1, 4], [20, "fixed", 3, 0], [58, "fixed", 3, 0], [59, "fixed", 0, 0],
  ] as const) {
    const design = outage.derive({ trials });
    const path = save(plan(design));
    const receipt = await record(design, {}, { variant });
    const out = join(folder, `result-${variant}-${trials}`);
    const lines = cli(code, "verify-campaign", path, receipt, "--out", out);
    const result = verifyCampaign(path, [receipt]);
    assert.equal(readFileSync(join(out, "campaign.json"), "utf8"), JSON.stringify(result));
    assert.deepEqual(result.counts, { planned: trials, evaluated: trials, failed });
    assert.deepEqual(result.reasons, failed ? ["failure"] : code === 3 ? ["too_few"] : []);
    assert.deepEqual(lines.slice(1, -1), code === 0 ? [] : [failed ? "Reasons: failure" : "Reasons: too_few"]);
    assert.deepEqual(result.cells.filter((cell) => cell.outcome === "Failed").map((cell) => cell.trial),
      failed ? [28, 40, 55, 56] : []);
    if (failed) {
      assert.equal(verifyCampaign(path, [receipt, receipt]).verdict, "violation");
      assert.equal(verifyCampaign(save({ ...plan(design), name: "other" }), [receipt]).verdict, "violation");
    }
  }
});

test("dropping the unfavourable run fools the ordinary pool but not the planned campaign", async () => {
  const design = outage.withSeed(884);
  const path = save(planCampaign(design, ["refund", "other"], 1, system, dataset));
  const clean = await record(design, {}, { variant: "broken" });
  const failed = await record(design.withSeed(885), { task: "other" }, { variant: "broken" });
  assert.equal(pool([readRecord(clean)]).verdict, "passed");
  const full = verifyCampaign(path, [clean, failed]);
  assert.equal(full.counts.failed, 5);
  assert.equal(full.verdict, "violation");
  const selected = verifyCampaign(path, [clean]);
  assert.equal(selected.verdict, "incomplete");
  assert.deepEqual(selected.reasons, ["absent"]);
});

test("campaign comparison pairs task cells rather than seeds", async () => {
  const beforeDesign = outage.withSeed(1);
  const afterDesign = outage.withSeed(2);
  const beforePlan = save(planCampaign(beforeDesign, ["refund"], 1, system, dataset));
  const afterPlan = save(planCampaign(afterDesign, ["refund"], 1, system, dataset));
  const beforeRecord = await record(beforeDesign, {}, { variant: "broken" });
  const afterRecord = await record(afterDesign, {}, { variant: "fixed" });
  const before = save(verifyCampaign(beforePlan, [beforeRecord]));
  const after = save(verifyCampaign(afterPlan, [afterRecord]));
  const output = join(folder, "campaign-comparison");
  cli(0, "compare-campaign", before, after, "--out", output);
  const paired = JSON.parse(readFileSync(join(output, "comparison.json"), "utf8")).paired as
    { pairs: number; before_only: number; after_only: number; mcnemar_p: number };
  assert.equal(paired.pairs, 59);
  assert.equal(paired.before_only, 4);
  assert.equal(paired.after_only, 0);
  assert.equal(paired.mcnemar_p, 0.125);

  const changed = JSON.parse(readFileSync(after, "utf8")) as { cells: { task: string }[] };
  (changed.cells[0] as { task: string }).task = "other";
  writeFileSync(after, JSON.stringify(changed));
  cli(2, "compare-campaign", before, after, "--out", output);
});

test("a planned cohort rejects omission, duplication and drift", async () => {
  const path = save(planCampaign(outage, ["refund", "other"], 1, system, dataset));
  const first = await record();
  const second = await record(outage.withSeed(2), { task: "other" });
  assert.equal(verifyCampaign(path, [second, first]).verdict, "passed");
  assert.deepEqual(verifyCampaign(path, [first]).reasons, ["absent"]);
  const duplicated = verifyCampaign(path, [first, second, first]);
  assert.deepEqual(duplicated.reasons, ["duplicated"]);
  assert.equal(duplicated.cells[0]?.outcome, "duplicated");
  assert.equal(duplicated.counts.evaluated, 59);
  assert.deepEqual(verifyCampaign(path, [first, await record(outage.withSeed(2))]).reasons, ["absent", "task"]);
  const single = save(plan());
  const copy = save(JSON.parse(readFileSync(second, "utf8")));
  assert.deepEqual(verifyCampaign(single, [second, copy]).reasons, ["absent", "duplicated", "task"]);
  for (const [key, reason] of [
    ["campaign", "task"], ["system", "system"], ["revision", "revision"], ["dataset", "dataset"], ["excluded", "excluded"],
  ] as const) {
    const result = verifyCampaign(single, [await record(outage, { [key]: "different" })]);
    assert.deepEqual(result.reasons, [reason]);
    assert.equal(result.counts.evaluated, 0);
  }
  const changed = Experiment.parse({ ...outage.definition(), max_calls: 50 });
  assert.deepEqual(verifyCampaign(single, [await record(changed)]).reasons, ["definition"]);
  const prefix = await record(outage.derive({ trials: 20 }));
  assert.deepEqual(verifyCampaign(single, [prefix]).reasons, ["absent"]);
  assert.deepEqual(verifyCampaign(single, [first, prefix]).reasons, ["duplicated"]);
});

test("cell order is independent of submission order and coincident seed residues cannot pass", async () => {
  const cohort = planCampaign(outage, ["refund", "other"], 1, system, dataset);
  const cells = cohort.cells.reverse().map((cell) => cell.task === "other" ? { ...cell, seed: 10001 } : cell);
  const result = verifyCampaign(save({ ...cohort, cells }), [
    await record(), await record(outage.withSeed(10001), { task: "other" }),
  ]);
  assert.deepEqual(result.cells, cells.map((cell) => ({ ...cell, outcome: "Passed", evaluated: true })));
  assert.deepEqual(result.reasons, ["repeated_seed"]);
});

test("an interrupted or failed control is not a treatment, and unexposed treatments cannot count", async () => {
  const path = save(plan());
  const interrupted = await record(outage, {}, { stop: () => true });
  const result = verifyCampaign(path, [interrupted]);
  assert.deepEqual(result.reasons, ["absent", "control", "excluded"]);
  const lines = cli(3, "verify-campaign", path, interrupted, "--out", "interrupted");
  assert.deepEqual(lines.slice(1), ["Reasons: absent, control, excluded", join("interrupted", "campaign.json")]);
  assert.equal(result.cells[0]?.outcome, "absent");
  assert.equal(result.verdict, "incomplete");
  const duplicate = verifyCampaign(path, [interrupted, interrupted]);
  assert.deepEqual(duplicate.reasons, ["absent", "duplicated", "control", "excluded"]);
  assert.equal(duplicate.cells[0]?.outcome, "absent");
  const failed = await record(outage, {}, { scenario: async () => ({ refunds: 0 }) });
  const bad = verifyCampaign(path, [failed]);
  assert.equal(bad.verdict, "violation");
  assert.deepEqual(bad.reasons, ["absent", "control"]);
  const missed = await record(outage, {}, { scenario: async (session) => {
    session.mark("replied");
    return { refunds: 1 };
  } });
  const unexposed = verifyCampaign(path, [missed]);
  assert.deepEqual(unexposed.reasons, ["exposure"]);
  assert.equal(unexposed.counts.evaluated, 0);
});

test("malformed inputs and a valid v1 record never replace an existing verification", async () => {
  const path = save(plan());
  const first = await record();
  const out = join(folder, "retained");
  cli(0, "verify-campaign", path, first, "--out", out);
  const output = join(out, "campaign.json");
  const original = readFileSync(output, "utf8");
  const v1 = await record(Experiment.load(join(ROOT, "experiments", "outage", "outage-v1.json")));
  assert.equal(readRecord(v1).apiVersion, "perturb.dev/v1");
  cli(2, "verify-campaign", path, v1, "--out", out);
  cli(2, "verify-campaign", path, first, save({}), "--out", out);
  cli(2, "verify-campaign", save({ ...plan(), stopping: "early" }), first, "--out", out);
  assert.equal(readFileSync(output, "utf8"), original);
});

test("verification never replaces its plan or a receipt named campaign.json, even through an alias", async () => {
  const path = save(plan());
  const receipt = await record();
  for (const kind of ["plan", "receipt", "copy", "hardlink", "symlink"]) {
    if (kind === "symlink" && process.platform === "win32") continue;
    const out = join(folder, `collision-${kind}`);
    mkdirSync(out);
    const output = join(out, "campaign.json");
    const original = readFileSync(kind === "plan" ? path : receipt);
    if (kind === "hardlink") linkSync(receipt, output);
    else if (kind === "symlink") symlinkSync(receipt, output);
    else writeFileSync(output, original);
    cli(2, "verify-campaign", kind === "plan" ? output : path, kind === "receipt" ? output : receipt, "--out", out);
    assert.deepEqual(readFileSync(output), original);
  }
});

test("a same-length output with different bytes is not an input copy", async () => {
  const path = save(plan());
  const receipt = await record();
  const out = join(folder, "same-length");
  mkdirSync(out);
  const output = join(out, "campaign.json");
  const copy = readFileSync(receipt);
  copy[copy.length - 1] = 0x20;
  writeFileSync(output, copy);
  cli(0, "verify-campaign", path, receipt, "--out", out);
  assert.equal(JSON.parse(readFileSync(output, "utf8")).verdict, "passed");
});

test("publication rechecks an output that became an input alias after preflight", async () => {
  const path = save(plan());
  const receipt = await record();
  const inputs = [path, receipt];
  const out = join(folder, "late-collision");
  mkdirSync(out);
  claimCampaign(out, inputs);
  const result = verifyCampaign(path, [receipt]);
  const output = join(out, "campaign.json");
  linkSync(path, output);
  assert.throws(() => reportCampaign(out, result, inputs), ValidationError);
  assert.deepEqual(readFileSync(output), readFileSync(path));
});
