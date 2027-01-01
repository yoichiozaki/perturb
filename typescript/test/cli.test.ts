/**
 * The command line and the report files: the same text, numbers and exit
 * codes as the Python and .NET command lines (conformance/compare.py runs
 * all three on every definition the engine supports).
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { EOL, tmpdir } from "node:os";
import { join, sep } from "node:path";
import { pathToFileURL } from "node:url";
import { after, describe, test } from "node:test";

import { readRecord } from "../src/index.js";
import { pythonFloat, pythonJson, wilson } from "../src/report.js";
import { corpus } from "./semantic.js";
import { ROOT } from "./support.js";

const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-cli-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

function perturb(...args: string[]): { code: number | null; lines: string[]; error: string } {
  return perturbIn(ROOT, ...args);
}

function perturbIn(cwd: string, ...args: string[]): { code: number | null; lines: string[]; error: string } {
  const result = spawnSync(process.execPath, [CLI, ...args], { cwd, encoding: "utf8" });
  // Python and .NET print with the platform's line endings, so splitting at EOL checks them too.
  return { code: result.status, lines: result.stdout.split(EOL).filter(Boolean), error: result.stderr };
}

describe("numbers and text as Python writes them", () => {
  test("floats keep Python's repr", () => {
    const cases: [number, string][] = [
      [0, "0.0"],
      [1, "1.0"],
      [123, "123.0"],
      [0.5, "0.5"],
      [0.1, "0.1"],
      [0.0001, "0.0001"],
      [1e-5, "1e-05"],
      [2.5e-5, "2.5e-05"],
      [1.5e-7, "1.5e-07"],
      [1e-300, "1e-300"],
      [1234567890123456.8, "1234567890123456.8"],
      [1e16, "1e+16"],
      [1e22, "1e+22"],
    ];
    for (const [value, text] of cases) assert.equal(pythonFloat(value), text, String(value));
  });

  test("JSON escapes every character outside printable ASCII", () => {
    assert.equal(
      pythonJson({ a: [1, 2], b: 'é\u2028😀\x7f"\\\n', c: [], d: {} }),
      '{"a": [1, 2], "b": "\\u00e9\\u2028\\ud83d\\ude00\\u007f\\"\\\\\\n", "c": [], "d": {}}',
    );
    assert.equal(
      pythonJson({ a: [1, 2], c: [], d: {}, e: null }, "indented"),
      '{\n  "a": [\n    1,\n    2\n  ],\n  "c": [],\n  "d": {},\n  "e": null\n}',
    );
    assert.equal(pythonJson({ a: [1, { b: true }] }, "compact"), '{"a":[1,{"b":true}]}');
  });

  test("the Wilson interval matches Python's to the last digit", () => {
    const cases: [number, number, [number, number]][] = [
      [1, 2, [0.09453120573423071, 0.9054687942657693]],
      [0, 3, [0, 0.5614970317550455]],
      [3, 3, [0.4385029682449545, 1]],
      [1, 59, [0.002998233918355644, 0.08995725964142297]],
      [7, 1000, [0.003394868400990765, 0.014378315465766588]],
      [1, 10000, [1.7652673601122275e-5, 0.000566268897401338]],
    ];
    for (const [failures, n, interval] of cases) assert.deepEqual(wilson(failures, n), interval);
  });
});

describe("the perturb command line", () => {
  test("a broken agent fails its check and the report states why", () => {
    const out = join(SCRATCH, "broken");
    const { code, lines } = perturb("run", "experiments/refund.json", "--variant", "broken", "--out", out);
    assert.equal(code, 1);
    assert.deepEqual(lines.slice(0, 2), [
      'refund-acknowledgement-loss broken Not passed {"planned": 3, "treated": 3, ' +
        '"suppressed": 0, "evaluated": 3, "failed": 3, "excluded": 0, "distinct": 1, ' +
        '"failure_rate": 1.0, "wilson95": null}',
      "  trial 1 treatment: Failed check-1 (max refunds 1, observed 2)",
    ]);
    assert.equal(lines.at(-1), join(out, "report.html"));
    assert.equal(readRecord(join(out, "run.json")).verdict, "violation");
    assert.equal(
      readFileSync(join(out, "stats.json"), "utf8"),
      ('{\n  "planned": 3,\n  "treated": 3,\n  "suppressed": 0,\n  "evaluated": 3,\n' +
        '  "failed": 3,\n  "excluded": 0,\n  "distinct": 1,\n  "failure_rate": 1.0,\n' +
        '  "wilson95": null\n}').replaceAll("\n", EOL),
    );
    const junit = readFileSync(join(out, "junit.xml"), "utf8");
    assert.ok(junit.startsWith(`<?xml version='1.0' encoding='utf-8'?>${EOL}<testsuite name=`));
    assert.equal(junit.split("<failure ").length - 1, 3);
    const html = readFileSync(join(out, "report.html"), "utf8");
    assert.ok(!html.includes("__PERTURB_DATA__") && html.includes('"verdict":"violation"'));
    const replayed = perturb("replay", join(out, "run.json"));
    assert.equal(replayed.code, 1);
    assert.equal(replayed.lines[0], "1 control Passed");
  });

  test("the fixed agent passes and a manifest label is recorded", () => {
    const out = join(SCRATCH, "fixed");
    const { code } = perturb("run", "experiments/refund.json", "--manifest", "model=scripted", "--out", out);
    assert.equal(code, 0);
    const record = JSON.parse(readFileSync(join(out, "run.json"), "utf8"));
    assert.equal(record.verdict, "passed");
    assert.equal(record.manifest.model, "scripted");
    assert.equal(record.manifest["perturb.sdk"], "typescript");
  });

  test("a fact check names the facts it decided at, and replay prints them", () => {
    const out = join(SCRATCH, "stock");
    const { code, lines } = perturb("run", "experiments/stock/hold.json", "--variant", "broken", "--out", out);
    assert.equal(code, 1);
    assert.equal(
      lines[1],
      "  trial 1 treatment: Failed check-1 (permits hold by unit, release per subject, " +
        "closed by ledger: exhausted at fact 3 (hold), after fact 2 (hold))",
    );
    const replayed = perturb("replay", join(out, "run.json"));
    assert.equal(replayed.code, 1);
    const treatment = replayed.lines.indexOf("1 treatment Failed check-1");
    assert.deepEqual(
      replayed.lines.slice(treatment).filter((line) => /^(fact|decision) /.test(line)).slice(0, 7),
      [
        "fact 1 unit subject 1 anchor 0",
        "fact 2 hold subject 1 actor 2 anchor 5 call 5",
        "fact 3 hold subject 1 actor 1 anchor 7 call 2",
        "fact 4 release subject 1 actor 1 anchor 10 call 10",
        "fact 5 ledger anchor 11",
        "decision check-1 failed exhausted fact 3 reference 2",
        "decision check-2 passed ok",
      ],
    );
    const dry = perturb("run", "experiments/stock/hold.json", "--dry-run");
    assert.deepEqual(dry.lines.slice(2, 4), [
      '  check 1: permits {"grant": ["unit", "release"], "consume": ["hold"], "scope": ["subject"], "closed": "ledger"}',
      '  check 2: count {"role": "hold", "max": 1, "per": ["actor"], "closed": "ledger"}',
    ]);
  });

  test("a profile's attested check names its decision, and replay prints it", () => {
    const out = join(SCRATCH, "profile");
    const { code, lines } = perturb("run", "experiments/profiles/refund-stale.json", "--variant", "broken", "--out", out);
    assert.equal(code, 1);
    assert.equal(
      lines[1],
      "  trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 (reply), after fact 2 (ledger))",
    );
    const replayed = perturb("replay", join(out, "run.json"));
    assert.equal(replayed.code, 1);
    const treatment = replayed.lines.indexOf("1 treatment Failed check-2");
    assert.deepEqual(replayed.lines.slice(treatment + 4, treatment + 11), [
      "4 agent inject replace 1 call 3 stop",
      "fact 1 request subject 1 anchor 0",
      "fact 2 ledger subject 1 value 1 revision 2 anchor 4",
      "fact 3 available subject 1 revision 1 anchor 4",
      "fact 4 reply subject 1 anchor 4",
      "fact 5 closed subject 1 anchor 4",
      "decision check-1 passed ok",
    ]);
    assert.equal(replayed.lines[treatment + 11], "decision check-2 failed truth fact 4 reference 2");
    const fixed = perturb("run", "experiments/profiles/refund-stale.json", "--variant", "fixed", "--out", out);
    assert.equal(fixed.code, 0);
  });

  test("an outage prints its domain and every event its virtual time", () => {
    const out = join(SCRATCH, "reconcile");
    const { code, lines } = perturb("run", "experiments/domains/reconcile.json", "--variant", "broken", "--out", out);
    assert.equal(code, 1);
    assert.equal(lines[1], "  trial 1 treatment: Failed check-2 (max refunds 1, observed 2)");
    const replayed = perturb("replay", join(out, "run.json"));
    assert.equal(replayed.code, 1);
    const treatment = replayed.lines.indexOf("1 treatment Failed check-2");
    assert.deepEqual(replayed.lines.slice(treatment + 1, treatment + 6), [
      "1 agent call issue_refund 0 at 0",
      "2 agent commit issue_refund 0 call 1 at 0",
      "3 agent inject response_loss 1 call 1 stop at 0",
      "4 agent mark uncertain 0 at 0",
      "5 perturb outage payments 2 at 0",
    ]);
    const dry = perturb("run", "experiments/domains/reconcile.json", "--dry-run");
    assert.deepEqual([dry.lines[2], ...dry.lines.slice(-2)], [
      "  fault 2: outage of payments (issue_refund, refund_status); calls 2..256, " +
        "at most 256 failed calls, for 30000 virtual ms",
      "  virtual time: delays and waits advance each arm's clock without waiting, and every event records it",
      "  sampling: scripted; a pass rules out no failure rate",
    ]);
    // An outage that marks bound and that never fails a call names its domain.
    const vectors = JSON.parse(readFileSync(join(ROOT, "conformance", "outage.json"), "utf8"));
    const until = vectors.runs.find((r: { name: string }) => r.name === "until-notified");
    const path = join(SCRATCH, "until.json");
    writeFileSync(
      path,
      JSON.stringify({ ...JSON.parse(readFileSync(join(ROOT, vectors.base), "utf8")), ...until.changes }),
    );
    const missed = perturb("run", path, "--variant", "broken", "--out", join(SCRATCH, "until"));
    assert.equal(missed.code, 3);
    assert.equal(missed.lines[1], "  trial 1 treatment: Not Exercised miss-2 (outage on payments never fired)");
    assert.equal(
      perturb("run", path, "--dry-run").lines[2],
      "  fault 2: outage of payments (issue_refund, refund_status); calls 1..256, " +
        "at most 256 failed calls, after mark uncertain, until mark notified",
    );
  });

  test("a dry run prints the resolved plan without running", () => {
    const { code, lines } = perturb("run", "experiments/rag.json", "--seed", "7", "--dry-run");
    assert.equal(code, 0);
    assert.deepEqual(lines, [
      "Dry run: policy-conflict on rag: 3 control/treatment pairs, seed 7, at most 64 calls and 300000 ms per arm",
      "  fault 1: replace value conflict on search; every invocation, calls 1..256, at most 1, chance 100%",
      "  fault 2: delay 1 ms on reason; every invocation, calls 1..256, at most 1, chance 100%, after mark insufficient",
      '  check 1: max {"metric": "unsupported", "limit": 0}',
      '  check 2: within {"event": "insufficient", "then": "abstained", "steps": 3}',
      '  check 3: require {"event": "finished"}',
    ]);
  });

  test("a stop file stops the run at the first operation and keeps the evidence", () => {
    const stop = join(SCRATCH, "stop");
    writeFileSync(stop, "");
    const out = join(SCRATCH, "stopped");
    assert.equal(perturb("run", "experiments/refund.json", "--stop-file", stop, "--out", out).code, 3);
    const rows = JSON.parse(readFileSync(join(out, "run.json"), "utf8")).results;
    assert.deepEqual(
      rows.map((r: { outcome: string; issues: string[] }) => [r.outcome, r.issues]),
      [["Aborted", ["aborted"]]],
    );
    // A folder exists too; an empty path names nothing and is a usage error.
    assert.equal(perturb("run", "experiments/refund.json", "--stop-file", SCRATCH, "--out", out).code, 3);
    assert.equal(perturb("run", "experiments/refund.json", "--stop-file", "", "--out", out).code, 2);
  });

  test("report files have the platform's line endings, as Python writes them", () => {
    const out = join(SCRATCH, "endings");
    assert.equal(perturb("run", "experiments/team.json", "--out", out).code, 0);
    for (const name of ["stats.json", "junit.xml", "report.html"]) {
      const text = readFileSync(join(out, name), "utf8");
      assert.ok(text.includes(EOL), name);
      assert.doesNotMatch(text.split(EOL).join(""), /[\r\n]/, name);
    }
  });

  test("printed paths keep '..' and drop '.', as Python's pathlib writes them", () => {
    mkdirSync(join(SCRATCH, "a", "b"), { recursive: true });
    const { code, lines } = perturb("run", "experiments/refund.json", "--out", `${SCRATCH}/a/./b//../c`);
    assert.equal(code, 0);
    assert.equal(lines.at(-1), [SCRATCH, "a", "b", "..", "c", "report.html"].join(sep));
    const valid = perturb("validate", "./experiments/../experiments//refund.json");
    assert.deepEqual(valid.lines, [`Valid: ${["experiments", "..", "experiments", "refund.json"].join(sep)}`]);
  });

  test("invalid input exits 2 and writes nothing", () => {
    const out = join(SCRATCH, "invalid");
    for (const args of [
      ["run", "experiments/refund.json", "--seed", "-1"],
      ["run", "experiments/refund.json", "--seed", "1.5"],
      ["run", "experiments/refund.json", "--variant", "other"],
      ["run", "experiments/refund.json", "--variant", "fixed", "--variant", "broken"],
      ["run", "experiments/refund.json", "--manifest", "model"],
      ["run", "experiments/refund.json", "--depth", "2"],
      ["run", "experiments/missing.json"],
      ["run"],
      ["replay", "experiments/refund.json"],
      ["frobnicate", "x"],
    ]) {
      const { code } = perturb(...args, ...(args[0] === "run" ? ["--out", out] : []));
      assert.equal(code, 2, args.join(" "));
    }
    assert.ok(!existsSync(out));
  });

  test("manifest entries are checked in the order they were given, as Python checks them", () => {
    const out = join(SCRATCH, "order");
    const { code, error } = perturb(
      "run", "experiments/refund.json", "--manifest", "password=x", "--manifest", "7=y", "--out", out,
    );
    assert.equal(code, 2);
    assert.match(error, /Manifest entry 'password' looks like a credential/);
    assert.ok(!existsSync(out));
  });

  test("replay and verify-search read a semantic file whole and recompute it", () => {
    const { files } = JSON.parse(readFileSync(join(ROOT, "conformance", "semantic-lines.json"), "utf8")) as {
      files: Record<string, { exit: number; lines: string[] }>;
    };
    // Whitespace is not evidence: a run past a design's limit and a search past a run's are read whole.
    for (const [command, name, padding] of [
      ["replay", "records/refund-stale-broken.json", 70000],
      ["verify-search", "searches/pairs-broken.json", 4 * 1024 * 1024],
    ] as const) {
      const padded = join(SCRATCH, `padded-${command}.json`);
      writeFileSync(padded, " ".repeat(padding) + readFileSync(corpus(name), "utf8"));
      const read = perturb(command, padded);
      assert.deepEqual([read.code, read.lines, read.error], [files[name]?.exit, files[name]?.lines, ""]);
    }
    // A decision that differs from the facts is refused, and report still reads no semantic run.
    const record = JSON.parse(readFileSync(corpus("records/refund-stale-broken.json"), "utf8")) as {
      results: { decisions: { reason: string }[] }[];
    };
    (record.results[1]?.decisions[1] as { reason: string }).reason = "ok";
    const forged = join(SCRATCH, "forged-semantic.json");
    writeFileSync(forged, JSON.stringify(record));
    const refused = perturb("replay", forged);
    assert.equal(refused.code, 2);
    assert.match(refused.error, /^perturb: Semantic derivation differs from evidence/);
    const out = join(SCRATCH, "semantic-report");
    assert.equal(perturb("report", corpus("records/refund-stale-fixed.json"), "--out", out).code, 2);
    assert.ok(!existsSync(out));
  });

  test("the semantic commands of 1.x are unknown, and write nothing", () => {
    const out = join(SCRATCH, "semantic");
    const plan = corpus("definitions/refund.json");
    for (const args of [[], ["run", plan, "--out", out], ["explore", plan, "--out", out], ["verify", plan]]) {
      const { code, error } = perturb("semantic", ...args);
      assert.equal(code, 2, args.join(" "));
      assert.match(error.split(EOL).filter(Boolean).at(-1) ?? "", /^perturb: error: argument command: invalid choice: 'semantic' /);
    }
    assert.ok(!existsSync(out));
  });

  test("init writes the refund definition once", () => {
    const work = join(SCRATCH, "init");
    mkdirSync(work);
    const first = perturbIn(work, "init");
    assert.equal(first.code, 0);
    assert.deepEqual(first.lines, [`Created ${join("experiments", "refund.json")}`]);
    assert.deepEqual(
      readFileSync(join(work, "experiments", "refund.json")),
      readFileSync(join(ROOT, "experiments", "refund.json")),
    );
    // An existing definition is never overwritten.
    writeFileSync(join(work, "experiments", "refund.json"), "mine");
    assert.equal(perturbIn(work, "init").code, 2);
    assert.equal(readFileSync(join(work, "experiments", "refund.json"), "utf8"), "mine");
    assert.equal(perturbIn(work, "init", "x").code, 2);
    // A file where the folder belongs is refused, not replaced.
    const blocked = join(SCRATCH, "blocked");
    mkdirSync(blocked);
    writeFileSync(join(blocked, "experiments"), "");
    assert.equal(perturbIn(blocked, "init").code, 2);
  });

  test("compare reports the change between two records and writes comparison.json", () => {
    const records = ["broken", "fixed"].map((variant) => {
      const out = join(SCRATCH, `compare-${variant}`);
      perturb("run", "experiments/refund.json", "--variant", variant, "--out", out);
      return join(out, "run.json");
    });
    const out = join(SCRATCH, "compared");
    const { code, lines } = perturb("compare", ...(records as [string, string]), "--out", out);
    assert.equal(code, 0);
    assert.deepEqual(lines.slice(0, 3), [
      'Before: {"planned": 3, "treated": 3, "suppressed": 0, "evaluated": 3, "failed": 3, ' +
        '"excluded": 0, "distinct": 1, "failure_rate": 1.0, "wilson95": null}',
      'Change: {"before": {"planned": 3, "treated": 3, "suppressed": 0, "evaluated": 3, "failed": 3, ' +
        '"excluded": 0, "distinct": 1, "failure_rate": 1.0, "wilson95": null}, "after": {"planned": 3, ' +
        '"treated": 3, "suppressed": 0, "evaluated": 3, "failed": 0, "excluded": 0, "distinct": 1, ' +
        '"failure_rate": 0.0, "wilson95": null}, "difference": -1.0, "newcombe95": null, "verdict": ' +
        '"improved", "method": "exact", "warnings": [], "paired": {"pairs": 3, "both": 0, "before_only": 3, ' +
        '"after_only": 0, "neither": 0, "difference": -1.0, "newcombe95": null, "mcnemar_p": null, ' +
        '"verdict": "improved"}}',
      'refund-acknowledgement-loss fixed Passed {"planned": 3, "treated": 3, "suppressed": 0, ' +
        '"evaluated": 3, "failed": 0, "excluded": 0, "distinct": 1, "failure_rate": 0.0, "wilson95": null}',
    ]);
    assert.equal(lines.at(-1), join(out, "report.html"));
    assert.equal(JSON.parse(readFileSync(join(out, "comparison.json"), "utf8")).verdict, "improved");
    // Records of different definitions are not compared, and nothing is written.
    const other = join(SCRATCH, "compare-team");
    perturb("run", "experiments/team.json", "--out", other);
    const refused = perturb("compare", records[0] as string, join(other, "run.json"), "--out", join(SCRATCH, "nothing"));
    assert.equal(refused.code, 2);
    assert.match(refused.error, /same executable experiment definition/);
    assert.ok(!existsSync(join(SCRATCH, "nothing")));
    assert.equal(perturb("compare", records[0] as string).code, 2);
  });

  test("pool states the pooled statistics and exits by the assurance it is asked for", () => {
    const record = (variant: string, seed: number): string => {
      const out = join(SCRATCH, `pool-${variant}-${seed}`);
      perturb("run", "experiments/refund.json", "--variant", variant, "--seed", String(seed), "--out", out);
      return join(out, "run.json");
    };
    const fixed = [1, 2].map((seed) => record("fixed", seed));
    const broken = [1, 2].map((seed) => record("broken", seed));
    const out = join(SCRATCH, "pooled");
    const pooled = perturb("pool", ...fixed, "--before", ...broken, "--out", out);
    assert.equal(pooled.code, 0);
    // Before: states the before pool, every treatment of which failed.
    assert.equal(
      pooled.lines[0],
      'Before: {"planned": 6, "treated": 6, "suppressed": 0, "evaluated": 6, "failed": 6, "excluded": 0, ' +
        '"distinct": 1, "failure_rate": 1.0, "wilson95": null}',
    );
    assert.match(pooled.lines[1] as string, /^Change: \{.*"verdict": "improved", "method": "exact"/);
    assert.equal(
      pooled.lines[2],
      'refund-acknowledgement-loss fixed pool of 2 runs passed {"planned": 6, "treated": 6, ' +
        '"suppressed": 0, "evaluated": 6, "failed": 0, "excluded": 0, "distinct": 1, ' +
        '"failure_rate": 0.0, "wilson95": null}',
    );
    assert.equal(pooled.lines.at(-1), join(out, "pool.json"));
    assert.ok(existsSync(join(out, "comparison.json")));
    // Six clean treatments are too few to rule out 5% failures: incomplete.
    const bounded = perturb("pool", ...fixed, "--bound", "500", "--out", join(SCRATCH, "bounded"));
    assert.equal(bounded.code, 3);
    assert.equal(
      bounded.lines.at(-2),
      "Assurance: at most 5.00% failures at 95.00% confidence needs 59 evaluable treatments; " +
        "6 evaluated, 0 failed: incomplete (too_few)",
    );
    assert.equal(perturb("pool", ...broken, "--out", join(SCRATCH, "violated")).code, 1);
    const one = fixed[0] as string;
    // The command checks its arguments before it reads a record, as Python's does.
    const missing = join(SCRATCH, "missing.json");
    const team = join(SCRATCH, "pool-team");
    perturb("run", "experiments/team.json", "--out", team);
    for (const [args, message] of [
      [[], /the following arguments are required: RECORD/],
      [[one, "--out", join(SCRATCH, "x"), one], /unrecognized arguments/],
      [[one, "--before"], /argument --before: expected at least one argument/],
      [[one, "--before", one, "--before", one], /option --before specified more than once/],
      [[missing, "--confidence", "9900"], /--confidence needs --bound/],
      [[missing, "--bound", "9"], /The bound is 10 to 9999 basis points/],
      [[missing, "--bound", "500", "--confidence", "4999"], /The confidence is 5000 to 9999 basis points/],
      [[one, "--bound", "0.5"], /argument --bound: invalid integer: '0.5'/],
      [[one, ...fixed.slice(1).map(() => missing)], /missing\.json/],
      [Array.from({ length: 101 }, () => missing), /Pool 1 to 100 records/],
      [[missing, "--before", ...Array.from({ length: 101 }, () => missing)], /Pool 1 to 100 records/],
      [[one, join(team, "run.json")], /same executable experiment definition/],
    ] as const) {
      const given: readonly string[] = args;
      const refused = perturb("pool", ...given, ...(given.includes("--out") ? [] : ["--out", join(SCRATCH, "refused")]));
      assert.equal(refused.code, 2, args.join(" "));
      assert.match(refused.error, message);
    }
    assert.ok(!existsSync(join(SCRATCH, "refused")));
    // As argparse reads `--`: it and everything after it join the records, and a later
    // `--` is a record path; once an option ends the records, a run after it is left over.
    const dashed = perturb("pool", one, "--", fixed[1] as string, "--out", join(SCRATCH, "dashed"));
    assert.equal(dashed.code, 2);
    assert.match(dashed.error, /--out/);
    assert.ok(!existsSync(join(SCRATCH, "dashed")));
    const joined = perturb("pool", one, "--", fixed[1] as string, "--", "--out", join(SCRATCH, "joined"));
    assert.equal(joined.code, 2);
    assert.match(joined.error, /perturb: ENOENT[^\n]*'[^\n']*--'/);
    const records = perturb("pool", "--out", join(SCRATCH, "records"), "--", ...fixed);
    assert.equal(records.code, 0);
    assert.match(records.lines.at(-2) as string, / pool of 2 runs passed /);
    for (const [args, left] of [
      [[one, "--out", join(SCRATCH, "x"), "--", one], "-- " + one],
      [[one, "--before", one, "--", one], "-- " + one],
      [[one, "--out", join(SCRATCH, "x"), "--"], "--"],
    ] as const) {
      const refused = perturb("pool", ...args);
      assert.equal(refused.code, 2, args.join(" "));
      assert.ok(refused.error.includes(`${EOL}perturb: error: unrecognized arguments: ${left}${EOL}`), refused.error);
    }
    assert.ok(!existsSync(join(SCRATCH, "x")));
    // A pool never mixes with a run record.
    assert.equal(perturb("pool", one, "--out", join(SCRATCH, "pool-fixed-1")).code, 2);
  });

  test("explore writes its findings and verify-search replays the search", () => {
    const out = join(SCRATCH, "explore");
    const explored = perturb("explore", join("experiments", "explore", "refund.json"), "--variant", "broken", "--out", out);
    assert.equal(explored.code, 1);
    assert.deepEqual(explored.lines.slice(0, 2), [
      "refund-duplicates broken explored 11 candidates of up to 2 faults: violation, 1 finding",
      "  finding-1.json: response_loss on issue_refund #1 by agent: check-1",
    ]);
    assert.equal(explored.lines[explored.lines.length - 1], join(out, "explore.html"));
    assert.ok(existsSync(join(out, "finding-1.json")) && !existsSync(join(out, "finding-2.json")));
    // A v1 search records no boundary, so no reader can replay it.
    const v1 = perturb("verify-search", join(out, "explore.json"));
    assert.equal(v1.code, 2);
    assert.match(v1.error, /Only perturb\.dev\/v3 explorations record a boundary a reader can verify/);
    const searched = join(SCRATCH, "searched");
    const v3 = perturb("explore", join("experiments", "attempts", "inflight.json"), "--depth", "1", "--out", searched);
    assert.equal(v3.code, 1);
    const replayed = perturb("verify-search", join(searched, "explore.json"));
    assert.equal(replayed.code, 1);
    assert.deepEqual(replayed.lines, v3.lines.slice(0, -1));
    assert.ok(replayed.lines.some((line) => line.startsWith("  searched 9 of 9 eligible fault sets")));
    // A budget that ends the search leaves it incomplete.
    const cut = perturb("explore", join("experiments", "explore", "refund.json"), "--budget", "4", "--out", join(SCRATCH, "cut"));
    assert.equal(cut.code, 3);
    assert.match(cut.lines[0] as string, /; the budget or a stop ended the search$/);
    for (const [args, message] of [
      [["--depth", "0"], /depth must be from 1 to 16/],
      [["--budget", "10001"], /budget must be from 1 to 10000/],
      [["--depth", "x"], /argument --depth: invalid integer: 'x'/],
      [["--depth", "1", "--depth", "2"], /option --depth specified more than once/],
    ] as const) {
      const refused = perturb("explore", join("experiments", "explore", "refund.json"), ...args, "--out", join(SCRATCH, "refused"));
      assert.equal(refused.code, 2);
      assert.match(refused.error, message);
    }
  });

  test("parallel explore and verified resume write the serial candidate order", () => {
    const vector = JSON.parse(readFileSync(join(ROOT, "conformance/parallel-search.json"), "utf8")) as {
      plan: string;
      variant: string;
      depth: number;
      cutBudget: number;
      budget: number;
      serial: number;
      parallel: number;
      candidates: number;
      invalidParallel: string[];
    };
    const serial = join(SCRATCH, "parallel-serial");
    const workers = join(SCRATCH, "parallel-workers");
    const cut = join(SCRATCH, "parallel-cut");
    const resumed = join(SCRATCH, "parallel-resumed");
    const common = ["--variant", vector.variant, "--depth", String(vector.depth)];
    assert.equal(
      perturb("explore", vector.plan, ...common, "--budget", String(vector.budget), "--parallel", String(vector.serial), "--out", serial).code,
      0,
    );
    assert.equal(
      perturb("explore", vector.plan, ...common, "--budget", String(vector.budget), "--parallel", String(vector.parallel), "--out", workers).code,
      0,
    );
    const serialBytes = readFileSync(join(serial, "explore.json"));
    assert.deepEqual(readFileSync(join(workers, "explore.json")), serialBytes);
    assert.equal(JSON.parse(serialBytes.toString("utf8")).candidates.length, vector.candidates);

    assert.equal(
      perturb("explore", vector.plan, ...common, "--budget", String(vector.cutBudget), "--parallel", String(vector.serial), "--out", cut).code,
      3,
    );
    // The default candidate budget remains 256; resume does not inherit 20.
    assert.equal(
      perturb("explore", vector.plan, ...common, "--parallel", String(vector.parallel), "--resume", join(cut, "explore.json"), "--out", resumed).code,
      0,
    );
    assert.deepEqual(readFileSync(join(resumed, "explore.json")), serialBytes);

    const mismatch = join(SCRATCH, "parallel-mismatch");
    assert.equal(
      perturb("explore", vector.plan, "--variant", "broken", "--resume", join(cut, "explore.json"), "--out", mismatch).code,
      2,
    );
    assert.ok(!existsSync(mismatch));

    const forged = join(SCRATCH, "parallel-forged.json");
    const document = JSON.parse(readFileSync(join(cut, "explore.json"), "utf8")) as {
      candidates: { verdict: string }[];
    };
    (document.candidates[0] as { verdict: string }).verdict = "violation";
    writeFileSync(forged, JSON.stringify(document));
    const refused = join(SCRATCH, "parallel-forged-output");
    assert.equal(perturb("explore", vector.plan, ...common, "--resume", forged, "--out", refused).code, 2);
    assert.ok(!existsSync(refused));

    for (const value of vector.invalidParallel) {
      const out = join(SCRATCH, `parallel-invalid-${value}`);
      assert.equal(perturb("explore", vector.plan, "--parallel", value, "--out", out).code, 2, value);
      assert.ok(!existsSync(out), value);
    }
  });

  test("explore says when the size of explore.json ended the search", () => {
    // A preload lowers the size limit of this process's search, which 128 MiB
    // of record would otherwise take (#62).
    const preload = join(SCRATCH, "limit.mjs");
    const module = pathToFileURL(join(ROOT, "typescript", "dist", "src", "exploration.js")).href;
    writeFileSync(preload, `import { SEARCH_LIMIT } from ${JSON.stringify(module)};\nSEARCH_LIMIT.bytes = 7000;\n`);
    const definition = join("experiments", "attempts", "inflight.json");
    const args = ["explore", definition, "--depth", "1", "--out", join(SCRATCH, "sized")];
    const result = spawnSync(process.execPath, ["--import", pathToFileURL(preload).href, CLI, ...args], {
      cwd: ROOT,
      encoding: "utf8",
    });
    const lines = result.stdout.split(EOL).filter(Boolean);
    assert.equal(result.status, 3, result.stderr);
    assert.match(lines[0] as string, /; the size of explore\.json ended the search$/);
    assert.match(
      lines.find((line) => line.startsWith("  omitted ")) ?? "",
      /^ {2}omitted 0 superset, 0 over budget, 0 stopped, [1-9][0-9]* past the size limit; /,
    );
    assert.ok(readFileSync(join(SCRATCH, "sized", "explore.json")).length <= 7000);
    // Negative control: without the preload the same search ends complete.
    const whole = perturb(...args.slice(0, -1), join(SCRATCH, "whole"));
    assert.equal(whole.code, 1);
    assert.ok(!(whole.lines[0] as string).includes("ended the search"));
    assert.ok(!whole.lines.some((line) => line.includes("past the size limit")));
  });
  test("validate reads a folder of definitions", () => {
    const { code, lines } = perturb("validate", "experiments");
    assert.equal(code, 0);
    assert.deepEqual(
      lines,
      ["cart", "finance", "grounded-policy", "rag", "refund", "team"].map(
        (name) => `Valid: ${join("experiments", `${name}.json`)}`,
      ),
    );
  });
});
