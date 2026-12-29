/**
 * Pooled runs and paired comparisons (roadmap 1.2), as python/tests/test_statistics.py
 * checks them: Newcombe's published intervals, the exact McNemar test rounded
 * once, the pool's guards and its assurance, and the files a pool writes.
 */

import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import {
  Check,
  Decision,
  Event,
  Experiment,
  Fact,
  Fault,
  Run,
  Trial,
  ValidationError,
  comparison,
  pool,
  report,
  reportPool,
  statistics,
  type Outcome,
} from "../src/index.js";
import { mcnemar } from "../src/report.js";

const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-statistics-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

const INJECTED = [new Event(1, "inject", "response_loss", "agent", 1)];
const Z2 = 1.959963984540054 ** 2;

function plan(trials: number, seed = 0, faults = [new Fault("post", "response_loss")], limit = 1): Experiment {
  return new Experiment("demo", "demo", "No extra writes.", faults, [new Check("max", "count", limit)], trials, seed);
}

interface Options {
  readonly seed?: number;
  readonly variant?: string;
  readonly manifest?: Record<string, string>;
  readonly varied?: boolean;
  readonly design?: Experiment;
}

/** A run whose treatment in trial n fails when n is in failures. */
function record(failures: Iterable<number>, trials: number, options: Options = {}): Run {
  const failing = new Set(failures);
  const rows: Trial[] = [];
  for (let n = 1; n <= trials; n += 1) {
    const failed = failing.has(n);
    rows.push(
      new Trial(n, "control", "Passed", [], new Map([["count", 0]]), []),
      new Trial(
        n,
        "treatment",
        failed ? "Failed" : "Passed",
        failed ? ["check-1"] : [],
        new Map([["count", options.varied === false ? 0 : n % 7]]),
        INJECTED,
      ),
    );
  }
  const design = options.design ?? plan(trials, options.seed ?? 0);
  return new Run("demo", "demo", options.variant ?? "x", rows, design, options.manifest ?? {});
}

function range(from: number, to: number): number[] {
  return Array.from({ length: Math.max(0, to - from + 1) }, (_, i) => from + i);
}

/**
 * Before and after runs whose pairs fall in Newcombe's 2x2 cells: e fail on
 * both sides, f only after, g only before, h on neither.
 */
function cells(e: number, f: number, g: number, h: number, options: Options = {}): [Run, Run] {
  const n = e + f + g + h;
  const later = range(1, e + f);
  const earlier = [...range(1, e), ...range(e + f + 1, e + f + g)];
  return [record(earlier, n, options), record(later, n, options)];
}

function rounded(x: number): number {
  return Number(x.toFixed(4));
}

/**
 * A run whose first failures of evaluated treatments fail; a failed control
 * suppresses each later treatment, so the design stays the same.
 */
function suppressed(failures: number, evaluated: number, total: number): Run {
  const rows: Trial[] = [];
  for (let n = 1; n <= total; n += 1) {
    if (n > evaluated) {
      rows.push(new Trial(n, "control", "Failed", ["check-1"], new Map([["count", 2]]), []));
      continue;
    }
    const outcome: Outcome = n <= failures ? "Failed" : "Passed";
    rows.push(
      new Trial(n, "control", "Passed", [], new Map([["count", 0]]), []),
      new Trial(n, "treatment", outcome, n <= failures ? ["check-1"] : [], new Map([["count", n % 7]]), INJECTED),
    );
  }
  return new Run("demo", "demo", "x", rows, plan(total));
}

// Newcombe (1998), "Improved confidence intervals for the difference between
// binomial proportions based on paired data", Table III, method 10. The row
// (1, 97, 1, 1) is left out: its method 10 lower limit is printed as 0.8736,
// but there eh < fg, so by the paper's own definition method 10 equals method
// 8, printed as 0.8737, which is what this implementation gives.
const TABLE_III: [[number, number, number, number], [number, number]][] = [
  [[36, 12, 2, 0], [0.0569, 0.3404]],
  [[20, 12, 2, 16], [0.0562, 0.3292]],
  [[18, 12, 2, 18], [0.0562, 0.329]],
  [[36, 14, 0, 0], [0.1528, 0.4167]],
  [[35, 14, 0, 1], [0.1461, 0.4175]],
  [[18, 14, 0, 18], [0.1441, 0.3963]],
  [[2, 97, 1, 0], [0.8721, 0.9854]],
  [[0, 29, 1, 0], [0.6666, 0.9882]],
  [[2, 98, 0, 0], [0.9178, 0.9945]],
  [[1, 98, 0, 1], [0.9171, 0.9916]],
  [[0, 30, 0, 0], [0.8395, 1.0]],
  [[54, 0, 0, 0], [-0.0664, 0.0664]],
  [[53, 0, 0, 1], [-0.0729, 0.0729]],
  [[30, 0, 0, 24], [-0.0358, 0.0358]],
  [[29, 0, 0, 25], [-0.0354, 0.0354]],
  [[28, 0, 0, 26], [-0.0352, 0.0352]],
  [[27, 0, 0, 27], [-0.0351, 0.0351]],
];

describe("paired comparison", () => {
  for (const [table, limits] of TABLE_III) {
    test(`Newcombe's method 10 for ${table.join(", ")}`, () => {
      const [e, f, g, h] = table;
      const paired = comparison(...cells(...table)).paired;
      assert.deepEqual(
        [paired.pairs, paired.both, paired.after_only, paired.before_only, paired.neither],
        [e + f + g + h, e, f, g, h],
      );
      assert.ok(Math.abs((paired.difference as number) - (f - g) / (e + f + g + h)) < 1e-12);
      assert.deepEqual(paired.newcombe95?.map(rounded), limits);
    });
  }

  test("pairing detects a change the unpaired interval cannot", () => {
    // 48% failed before and 40% after; the eight that recovered drive the change.
    const change = comparison(...cells(40, 0, 8, 52));
    assert.equal(change.verdict, "no_detectable_change");
    assert.equal(change.paired.verdict, "improved");
    assert.ok((change.paired.newcombe95 as [number, number])[1] < 0);
    // Exact McNemar: 0 against 8 discordant pairs, 2 / 2^8.
    assert.equal(change.paired.mcnemar_p, 0.0078125);
    assert.equal(comparison(...cells(36, 12, 2, 0)).paired.mcnemar_p, 212 / 16384);
    assert.equal(comparison(...cells(27, 0, 0, 27)).paired.mcnemar_p, 1);
  });

  test("deterministic pairs give the sign without inference", () => {
    const before = record(range(1, 10), 10, { varied: false });
    const paired = comparison(before, record([], 10, { varied: false })).paired;
    assert.deepEqual(paired, {
      pairs: 10,
      both: 0,
      before_only: 10,
      after_only: 0,
      neither: 0,
      difference: -1,
      newcombe95: null,
      mcnemar_p: null,
      verdict: "improved",
    });
    // A failed control suppresses its treatment, so nothing can be paired.
    const control = new Trial(1, "control", "Failed", ["check-1"], new Map([["count", 2]]), []);
    const clean = record([], 1);
    const suppressed = new Run("demo", "demo", "x", [control], clean.design);
    assert.equal(comparison(suppressed, clean).paired.verdict, "insufficient");
  });

  test("the McNemar p-value is rounded once into binary64, subnormals included", () => {
    const bits = (x: number): bigint => {
      const view = new DataView(new ArrayBuffer(8));
      view.setFloat64(0, x);
      return view.getBigUint64(0);
    };
    // The values Python's float(Fraction(2 * tail, 2**n)) gives.
    const cases: [number, number, bigint][] = [
      [7, 1078, 0x000133f309c0ce73n],
      [0, 1075, 0x1n],
      [1075, 0, 0x1n],
      // 2^-1075 is halfway between 0 and the smallest subnormal: half to even.
      [0, 1076, 0x0n],
      [0, 1077, 0x0n],
      [1, 1076, 0x10en],
      [2, 1074, 0x46bb2n],
      [3, 1100, 0x1n],
      [40, 1060, 0x0a7fd4e0519f6f7fn],
      [5000, 5000, 0x3ff0000000000000n],
      [0, 10000, 0x0n],
      [0, 0, 0x3ff0000000000000n],
      [12, 2, 0x3f8a800000000000n],
    ];
    for (const [b, c, expected] of cases) assert.equal(bits(mcnemar(b, c)), expected, `${b}, ${c}`);
  });

  test("Newcombe's published example (a): 56/70 against 48/80", () => {
    const change = comparison(suppressed(48, 80, 80), suppressed(56, 70, 80));
    assert.deepEqual([change.warnings, change.method], [["attrition"], "newcombe"]);
    assert.ok(Math.abs((change.difference as number) - 0.2) < 1e-12);
    assert.deepEqual(change.newcombe95?.map(rounded), [0.0524, 0.3339]);
    assert.equal(change.verdict, "regressed");
  });

  test("the unpaired interval squares by products, rounded once", () => {
    // The Windows C runtime's pow(x, 2), which Python's ** 2 and .NET's Math.Pow
    // called, is not correctly rounded for some of these squares; with it these
    // limits moved by up to 16 units in the last place.
    const cases: [[number, number, number], [number, number, number], [number, number]][] = [
      [[1, 3, 20], [8, 20, 20], [-0.42680932993743326, 0.4122751104001815]],
      [[3, 7, 38], [4, 38, 38], [-0.6505112987949018, -0.020657622066037384]],
    ];
    for (const [before, later, limits] of cases) {
      const change = comparison(suppressed(...before), suppressed(...later));
      assert.deepEqual([change.method, change.newcombe95], ["newcombe", limits]);
    }
  });

  test("two records must come from the same executable definition, seed included", () => {
    assert.throws(() => comparison(record([], 3, { seed: 1 }), record([], 3, { seed: 2 })), /same executable/);
    const other = plan(3, 0, undefined, 2);
    assert.throws(() => comparison(record([], 3), record([], 3, { design: other })), /same executable/);
  });

  test("without declared sampling, the exact sign needs uniform traces on both sides", () => {
    const uniform = [record(range(1, 10), 10, { varied: false }), record([], 10, { varied: false })] as const;
    const varied = [record(range(1, 10), 10), record([], 10)] as const;
    assert.equal(comparison(...uniform).method, "exact");
    assert.equal(comparison(uniform[0], varied[1]).method, "newcombe");
    assert.equal(comparison(varied[0], uniform[1]).method, "newcombe");
  });

  test("with declared sampling, attrition on either side makes an improvement insufficient", () => {
    const base = plan(30);
    const design = new Experiment(
      base.name,
      base.target,
      base.hypothesis,
      base.faults,
      base.checks,
      base.trials,
      base.seed,
      base.maxCalls,
      base.deadlineMs,
      base.apiVersion,
      "independent",
    );
    const failing = record(range(1, 30), 30, { design });
    const passing = record([], 30, { design });
    // The last treatment never ran.
    const short = (run: Run): Run =>
      new Run(run.name, run.target, run.variant, run.results.slice(0, -1), run.design, run.manifest);
    let change = comparison(failing, passing);
    assert.deepEqual([change.method, change.verdict, change.paired.verdict], ["newcombe", "improved", "improved"]);
    for (const [before, later] of [
      [failing, short(passing)],
      [short(failing), passing],
    ] as const) {
      change = comparison(before, later);
      assert.deepEqual(change.warnings, ["attrition"]);
      assert.deepEqual([change.verdict, change.paired.verdict], ["insufficient", "insufficient"]);
    }
    // Attrition never hides a regression.
    change = comparison(short(passing), failing);
    assert.deepEqual([change.verdict, change.paired.verdict], ["regressed", "regressed"]);
  });
});

describe("pools", () => {
  test("a pool sums runs and bounds a rare failure", () => {
    const runs = range(1, 5).map((seed) => record([], 100, { seed }));
    const summary = pool(runs);
    const stats = summary.statistics;
    assert.deepEqual([summary.runs, summary.seeds, summary.verdict], [5, [1, 2, 3, 4, 5], "passed"]);
    assert.deepEqual([stats.planned, stats.evaluated, stats.failed], [500, 500, 0]);
    // No failure in 500 independent trials bounds the rate below 0.77%.
    const [low, high] = stats.wilson95 as [number, number];
    assert.equal(low, 0);
    assert.ok(Math.abs(high - Z2 / (500 + Z2)) < 1e-12);
    assert.deepEqual(summary.warnings, []);
    runs[2] = record([7], 100, { seed: 3 });
    const failed = pool(runs);
    assert.deepEqual([failed.verdicts[2], failed.verdict, failed.statistics.failed], ["violation", "violation", 1]);
  });

  test("a pool accepts only samples of one system", () => {
    const one = record([], 3, { seed: 1 });
    const two = record([], 3, { seed: 2 });
    const other = record([], 3, { design: plan(3, 2, undefined, 2) });
    assert.throws(() => pool([one, other]), /definition/);
    assert.throws(() => pool([one, record([], 3, { seed: 2, variant: "y" })]), /variant/);
    assert.throws(
      () => pool([record([], 3, { seed: 1, manifest: { model: "a" } }), record([], 3, { seed: 2, manifest: { model: "b" } })]),
      /the manifest entry model differs/,
    );
    // The first entry that differs, in Python's order, names the difference.
    assert.throws(
      () => pool([record([], 3, { manifest: { zone: "a", app: "a" } }), record([], 3, { manifest: { zone: "b" } })]),
      /the manifest entry app differs/,
    );
    pool([record([], 3, { seed: 1, manifest: { "perturb.os": "linux" } }), two]);
    assert.throws(() => pool([]), /1 to 100/);
    assert.throws(() => pool(range(0, 100).map((seed) => record([], 1, { seed }))), /1 to 100/);
    assert.throws(() => pool([]), ValidationError);
  });

  test("a repeated seed is flagged only when draws repeat", () => {
    const same = [record([], 3, { seed: 1 }), record([], 3, { seed: 1 })];
    assert.deepEqual(pool(same).warnings, []);
    const chance = [new Fault("post", "response_loss", null, null, null, 5000)];
    const drawn = same.map((r) => new Run(r.name, r.target, r.variant, r.results, plan(3, 1, chance)));
    assert.deepEqual(pool(drawn).warnings, ["repeated_seed"]);
    // Draws depend on the seed modulo 10,000, and on nothing coarser.
    const chancy = (seed: number): Run => record([1], 2, { seed, design: plan(2, seed, [new Fault("op", "fail", null, null, null, 5000)]) });
    assert.ok(pool([chancy(7), chancy(10007)]).warnings.includes("repeated_seed"));
    assert.ok(!pool([chancy(7), chancy(8)]).warnings.includes("repeated_seed"));
    assert.ok(!pool([chancy(7), chancy(1007)]).warnings.includes("repeated_seed"));
  });

  test("a pooled comparison pairs by seed, the k-th run of a seed with the k-th", () => {
    const before = [1, 2].map((seed) => record(range(1, 10), 10, { seed }));
    const later = [2, 3].map((seed) => record([], 10, { seed }));
    const change = comparison(before, later);
    assert.deepEqual([change.before.evaluated, change.after.evaluated], [20, 20]);
    assert.deepEqual([change.verdict, change.method], ["improved", "newcombe"]);
    assert.deepEqual([change.paired.pairs, change.paired.before_only, change.paired.after_only], [10, 10, 0]);
    assert.throws(() => comparison(before, [record([], 10, { design: plan(10, 0, undefined, 2) })]), /definition/);
    // Two runs of seed 5 on each side pair in order: the first fails only on the left.
    const left = [record([1], 3, { seed: 5 }), record([], 3, { seed: 5 })];
    const right = [record([], 3, { seed: 5 }), record([], 3, { seed: 5 })];
    assert.deepEqual([comparison(left, right).paired.pairs, comparison(left, right).paired.before_only], [6, 1]);
    assert.equal(comparison(left, right.slice(0, 1)).paired.pairs, 3);
  });

  test("a treatment that differs only in its facts or decisions is a distinct pattern", () => {
    const row = (trial: number, facts: Fact[], decisions: Decision[]): Trial[] => [
      new Trial(trial, "control", "Passed", [], new Map(), []),
      new Trial(trial, "treatment", "Passed", [], new Map(), INJECTED, undefined, facts, decisions),
    ];
    const ok = new Decision(true, "ok");
    const of = (...rows: Trial[][]): Run => new Run("demo", "demo", "x", rows.flat(), plan(rows.length));
    const varied = of(
      row(1, [new Fact("hold", { subject: 1 })], [ok]),
      row(2, [new Fact("hold", { subject: 2 })], [ok]),
      row(3, [new Fact("hold", { subject: 2 })], [new Decision(true, "ok", 1)]),
    );
    assert.equal(statistics(varied).distinct, 3);
    // Negative control: the same facts and decisions are one pattern, which states no interval.
    const same = statistics(of(row(1, [new Fact("hold")], [ok]), row(2, [new Fact("hold")], [ok])));
    assert.deepEqual([same.distinct, same.wilson95], [1, null]);
  });

  test("a treatment that differs only in its virtual time is a distinct pattern", () => {
    const timed = (time: number): Trial =>
      new Trial(1, "treatment", "Passed", [], new Map([["count", 0]]), [
        new Event(1, "inject", "response_loss", "agent", 1, 0, null, null, false, time),
      ]);
    const control = new Trial(1, "control", "Passed", [], new Map([["count", 0]]), []);
    const rows = (time: number): Trial[] => [control, timed(time)];
    const design = plan(1);
    const runs = [new Run("demo", "demo", "x", rows(0), design), new Run("demo", "demo", "x", rows(5), design.withSeed(1))];
    assert.equal(pool(runs).statistics.distinct, 2);
    // Negative control: the same times are one pattern.
    const same = [runs[0] as Run, new Run("demo", "demo", "x", rows(0), design.withSeed(1))];
    assert.equal(pool(same).statistics.distinct, 1);
  });

  test("a pool takes its worst run's verdict and warns of a run that stopped early", () => {
    // The second treatment ends with outcome, without failing a check.
    const halted = (outcome: Outcome, seed: number): Run => {
      const base = record([], 3, { seed });
      const rows = base.results.map((row, index) =>
        index === 3 ? new Trial(row.trial, row.arm, outcome, ["infrastructure"], row.metrics, row.events) : row,
      );
      return new Run(base.name, base.target, base.variant, rows, base.design, base.manifest);
    };
    const failed = record([1], 3, { seed: 1 });
    const stopped = halted("Infrastructure Error", 2);
    assert.deepEqual([failed.verdict, stopped.verdict], ["violation", "incomplete"]);
    assert.equal(pool([failed, stopped]).verdict, "violation");
    assert.equal(pool([stopped, failed]).verdict, "violation");
    assert.equal(pool([record([], 3, { seed: 1 }), stopped]).verdict, "incomplete");
    for (const outcome of ["Aborted", "Infrastructure Error"] as const) {
      assert.ok(pool([record([], 3, { seed: 1 }), halted(outcome, 2)]).warnings.includes("stopped_early"), outcome);
      assert.ok(comparison(record([], 3, { seed: 2 }), halted(outcome, 2)).warnings.includes("stopped_early"), outcome);
    }
    // Negative control: runs that ended every arm warn of nothing.
    assert.deepEqual(pool([record([], 3, { seed: 1 }), record([1], 3, { seed: 2 })]).warnings, []);
  });

  test("a passed pool too small for the bound is incomplete", () => {
    const runs = [record([], 20)];
    assert.equal(pool(runs).verdict, "passed");
    assert.ok(!("assurance" in pool(runs)));
    const out = join(SCRATCH, "bound");
    const summary = reportPool(runs, out, null, { bound: 500 });
    assert.deepEqual(summary.assurance, {
      bound: 500,
      confidence: 9500,
      evaluated: 20,
      failed: 0,
      required: 59,
      verdict: "incomplete",
      reason: "too_few",
    });
    const written = JSON.parse(readFileSync(join(out, "pool.json"), "utf8"));
    assert.equal(Object.keys(written).at(-1), "assurance");
    assert.deepEqual(written, JSON.parse(JSON.stringify(summary)));
    const enough = [1, 2].map((seed) => record([], 30, { seed }));
    assert.equal(pool(enough, { bound: 500 }).assurance?.verdict, "passed");
    const uniform = [1, 2].map((seed) => record([], 30, { seed, varied: false }));
    assert.equal(pool(uniform, { bound: 500 }).assurance?.reason, "uniform");
  });

  test("a bound or confidence out of range is refused, and a confidence needs a bound", () => {
    for (const [bound, confidence] of [
      [9, 9500],
      [10000, 9500],
      [500, 4999],
      [500, 10000],
    ] as const) {
      assert.throws(() => pool([record([], 3)], { bound, confidence }), ValidationError);
    }
    assert.throws(() => pool([record([], 3)], { confidence: 9900 }), /needs a bound/);
  });

  test("a pool report replaces its outputs and never mixes with a run", () => {
    const out = join(SCRATCH, "replaced");
    const runs = [1, 2].map((seed) => record([1], 4, { seed }));
    reportPool(runs, out, [1, 2].map((seed) => record([1, 2], 4, { seed })));
    assert.equal(JSON.parse(readFileSync(join(out, "pool.json"), "utf8")).runs, 2);
    assert.equal(JSON.parse(readFileSync(join(out, "comparison.json"), "utf8")).paired.pairs, 8);
    reportPool(runs, out);
    assert.ok(!existsSync(join(out, "comparison.json")));
    report(runs[0] as Run, out);
    assert.ok(!existsSync(join(out, "pool.json")));
    assert.throws(() => reportPool(runs, out), /a run record/);
    const explored = join(SCRATCH, "explored");
    reportPool(runs, explored);
    writeFileSync(join(explored, "explore.json"), "{}");
    assert.throws(() => reportPool(runs, explored), /an exploration/);
  });

  test("a report with a before record writes the comparison, and a later report removes it", () => {
    const out = join(SCRATCH, "compared");
    const earlier = record([1, 2], 3);
    const later = record([], 3);
    report(later, out, earlier);
    const change = JSON.parse(readFileSync(join(out, "comparison.json"), "utf8"));
    // Two failures in three trials against none is too few to rule out no change.
    assert.deepEqual([change.verdict, change.method], ["no_detectable_change", "newcombe"]);
    assert.deepEqual(change.newcombe95, [-0.9385080552796037, 0.05856874558467484]);
    assert.deepEqual(Object.keys(change), [
      "before",
      "after",
      "difference",
      "newcombe95",
      "verdict",
      "method",
      "warnings",
      "paired",
    ]);
    const page = readFileSync(join(out, "report.html"), "utf8");
    assert.ok(page.includes('"comparison":{"before":{"planned":3'));
    // The page embeds the before record beside the after one.
    assert.ok(!page.includes('{"before":null'));
    report(later, out);
    assert.ok(!existsSync(join(out, "comparison.json")));
    assert.ok(readFileSync(join(out, "report.html"), "utf8").includes('{"before":null'));
    assert.throws(() => report(later, out, record([], 3, { seed: 1 })), /same executable/);
    assert.equal(statistics(later).evaluated, 3);
  });
});
