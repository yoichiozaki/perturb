/**
 * What a run record says to a reader: its statistics, an explanation of each
 * arm that did not pass, and the report files that the other runtimes'
 * command lines write (python/perturb/reporting.py). Every number and line is
 * written as Python writes it, so the three command lines print the same text.
 */

import { createHash, randomBytes } from "node:crypto";
import {
  closeSync,
  existsSync,
  fstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  readSync,
  readdirSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { EOL } from "node:os";
import { join, parse as parsePath, sep } from "node:path";

import {
  Run,
  arms,
  assurance,
  assuranceText,
  callsMade,
  evaluable,
  type Assurance,
  type Trial,
  type Verdict,
} from "./engine.js";
import { exact, orderedDefinition, type Candidate, type Exploration, type SearchHalt } from "./exploration.js";
import {
  Float,
  evidenceJson,
  pythonFloat,
  pythonJson,
  RECORD_LIMIT,
  Registered,
  ValidationError,
  type Check,
  type Experiment,
  Fault,
  type JsonObject,
  type Layout,
} from "./model.js";

export { pythonFloat, pythonJson };
import { DECIDED } from "./obligations.js";

/** The most records a pool holds, as in the other runtimes. */
export const MAX_POOL = 100;

/** Treatment counts and the failure rate among evaluable treatments. */
export interface Statistics {
  readonly planned: number;
  readonly treated: number;
  readonly suppressed: number;
  readonly evaluated: number;
  readonly failed: number;
  readonly excluded: number;
  readonly distinct: number;
  readonly failure_rate: number | null;
  readonly wilson95: readonly [number, number] | null;
}

const Z95 = 1.959963984540054;

/** The Wilson score interval at 95% for failures among n trials. */
export function wilson(failures: number, n: number): [number, number] {
  const p = failures / n;
  const half = Z95 * Math.sqrt((p * (1 - p)) / n + (Z95 * Z95) / (4 * n * n));
  const center = p + (Z95 * Z95) / (2 * n);
  const divisor = 1 + (Z95 * Z95) / n;
  return [
    failures === 0 ? 0 : (center - half) / divisor,
    failures === n ? 1 : (center + half) / divisor,
  ];
}

/**
 * What makes two evaluated treatments different, ignoring the trial number: every field of every event, the metrics,
 * the issues, and with declared facts every fact and decision.
 */
function signature(row: Trial): string {
  const metrics = [...row.metrics].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  const events = row.events.map((e) => [
    e.seq,
    e.kind,
    e.name,
    e.agent,
    e.rule,
    e.call,
    e.stop,
    e.exposure,
    e.gather,
    e.time,
  ]);
  const facts = row.facts.map((f) => f.document());
  const decisions = row.decisions.map((d) => d.document());
  return JSON.stringify([events, metrics, row.issues, facts, decisions]);
}

/** The treatment statistics of runs of one design, summed. */
function summarize(runs: readonly Run[]): Statistics {
  const rows = runs.flatMap((run) => run.results.filter((r) => r.arm === "treatment"));
  const complete = runs.flatMap((run) => run.results.filter((r) => evaluable(run, r)));
  const planned = runs.reduce((sum, run) => sum + run.design.trials, 0);
  const n = complete.length;
  const failures = complete.filter((r) => r.outcome === "Failed").length;
  const distinct = new Set(complete.map(signature)).size;
  // A Wilson interval describes samples: as the definition declares them (ADR 0027), else when the traces vary.
  const sampling = runs[0]?.design.sampling ?? null;
  const interval = sampling === null ? distinct > 1 : sampling === "independent" && n > 0;
  return {
    planned,
    treated: rows.length,
    suppressed: planned - rows.length,
    evaluated: n,
    failed: failures,
    excluded: rows.length - n,
    distinct,
    failure_rate: n ? failures / n : null,
    wilson95: interval ? wilson(failures, n) : null,
  };
}

/**
 * Treatment counts and the failure rate among evaluable treatments.
 * suppressed counts planned treatments that never ran; excluded counts
 * treatments that ran but cannot be evaluated. The Wilson interval assumes
 * independent trials: it is reported when the definition declares independent
 * sampling, never when it declares scripted trials, and otherwise when the
 * treatments' traces vary.
 */
export function statistics(run: Run): Statistics {
  return summarize([run]);
}

function float(x: number | null): Float | null {
  return x === null ? null : new Float(x);
}

function statisticsValue(stats: Statistics): object {
  return { ...stats, failure_rate: float(stats.failure_rate), wilson95: stats.wilson95?.map((x) => new Float(x)) ?? null };
}

/** The statistics as Python's json.dumps writes them. */
export function statisticsJson(stats: Statistics, layout: Layout = "spaced"): string {
  return pythonJson(statisticsValue(stats), layout);
}

/**
 * Runs of one definition pooled into one set of treatment statistics. verdict
 * is the worst run's, or the assurance's when the definition declares
 * independent sampling; warnings flags evidence the rates alone hide.
 */
export interface Pool {
  readonly runs: number;
  readonly seeds: readonly number[];
  readonly verdicts: readonly Verdict[];
  readonly verdict: Verdict;
  readonly statistics: Statistics;
  readonly warnings: readonly string[];
  readonly assurance?: Assurance;
}

export interface PoolOptions {
  /** A failure rate, in basis points, that the pool should rule out. */
  readonly bound?: number | null;
  /** The confidence for bound, in basis points; 9500 by default. */
  readonly confidence?: number;
}

/** What a comparison concludes about the treatment failure rate. */
export type Change = "regressed" | "improved" | "unchanged" | "no_detectable_change" | "insufficient";

/**
 * Each evaluable treatment paired with the one of the same seed and trial on
 * the other side: both failed, before_only and after_only are the discordant
 * pairs, neither failed. newcombe95 is Newcombe's (1998) method 10 interval for
 * paired data and mcnemar_p the exact two-sided McNemar p-value; both assume
 * independent pairs and both are null for deterministic runs, whose verdict is
 * the sign of the difference.
 */
export interface Paired {
  readonly pairs: number;
  readonly both: number;
  readonly before_only: number;
  readonly after_only: number;
  readonly neither: number;
  readonly difference: number | null;
  readonly newcombe95: readonly [number, number] | null;
  readonly mcnemar_p: number | null;
  readonly verdict: Change;
}

/**
 * The treatment failure-rate change from before to after, with a Newcombe
 * hybrid score interval that assumes independent trials, and the paired
 * analysis. method is exact, newcombe or null.
 */
export interface Comparison {
  readonly before: Statistics;
  readonly after: Statistics;
  readonly difference: number | null;
  readonly newcombe95: readonly [number, number] | null;
  readonly verdict: Change;
  readonly method: "exact" | "newcombe" | null;
  readonly warnings: readonly string[];
  readonly paired: Paired;
  /** What the hosts of two perturb.dev/v3 sides registered differently (ADR 0052). */
  readonly registered?: RegisteredChange;
}

/** Operations by capability and custom kinds by phase (ADR 0052). */
export interface Registrations {
  readonly operations: Readonly<Record<string, string>>;
  readonly kinds: Readonly<Record<string, string>>;
}

/**
 * What the later side registered that the earlier did not (added) and the
 * reverse (removed); a changed capability or phase is both.
 */
export interface RegisteredChange {
  readonly added: Registrations;
  readonly removed: Registrations;
}

function registeredChange(before: Registered, after: Registered): RegisteredChange {
  const only = (a: ReadonlyMap<string, string>, b: ReadonlyMap<string, string>): Record<string, string> =>
    Object.fromEntries([...a].filter(([key, value]) => b.get(key) !== value));
  return {
    added: { operations: only(after.operations, before.operations), kinds: only(after.kinds, before.kinds) },
    removed: { operations: only(before.operations, after.operations), kinds: only(before.kinds, after.kinds) },
  };
}

function registeredLines(change: RegisteredChange): string[] {
  const lines: string[] = [];
  for (const side of ["added", "removed"] as const) {
    for (const [what, field] of [["operation", "operations"], ["kind", "kinds"]] as const) {
      for (const [name, value] of Object.entries(change[side][field])) {
        lines.push(`  registered: ${side} ${what} ${name} (${value})`);
      }
    }
  }
  return lines;
}

function sameRegistrations(a: Registered | null, b: Registered | null): boolean {
  return a === null ? b === null : b !== null && a.equals(b);
}

/** The executable design as its definition states it, without the seed unless seeded. */
function executable(run: Run, seeded = false): string {
  const { seed, ...rest } = run.design.definition();
  return JSON.stringify(seeded ? { ...rest, seed } : rest);
}

// The host's entries describe the system under test; perturb.* describe the SDK.
function host(run: Run): Map<string, string> {
  return new Map(Object.entries(run.manifest).filter(([key]) => !key.startsWith("perturb.")));
}

/** The runs, checked to be samples of one system under one plan. */
function pooled(runs: readonly Run[]): readonly [Run, ...Run[]] {
  const [first, ...rest] = runs;
  if (first === undefined || runs.length > MAX_POOL) {
    throw new ValidationError(`Pool 1 to ${MAX_POOL} records`);
  }
  const design = executable(first);
  const ours = host(first);
  for (const run of rest) {
    if (executable(run) !== design) {
      throw new ValidationError(
        "Pool records made with the same executable experiment definition; only the seed may differ",
      );
    }
    if (run.variant !== first.variant) throw new ValidationError("Pool records of one variant");
    const theirs = host(run);
    const differ = [...new Set([...ours.keys(), ...theirs.keys()])]
      .filter((key) => ours.get(key) !== theirs.get(key))
      .sort();
    if (differ.length > 0) {
      throw new ValidationError(`Pool records of one system: the manifest entry ${differ[0]} differs`);
    }
    if (!sameRegistrations(run.registered, first.registered)) {
      throw new ValidationError("Pool records of one system: the registrations differ");
    }
  }
  return [first, ...rest];
}

function residues(runs: readonly Run[]): number {
  return new Set(runs.map((run) => run.design.seed % 10000)).size;
}

// Draws depend on seed % 10000, so congruent seeds repeat every chance draw.
function repeats(runs: readonly Run[]): boolean {
  return residues(runs) < runs.length && (runs[0]?.design.faults.some((f) => f.chance < 10000) ?? false);
}

function cautions(sides: readonly (readonly Run[])[], stats: readonly Statistics[]): string[] {
  const warnings: string[] = [];
  const stopped = sides.some((side) =>
    side.some((run) => run.results.some((r) => r.outcome === "Aborted" || r.outcome === "Infrastructure Error")),
  );
  if (stopped) warnings.push("stopped_early");
  if (stats.some((s) => s.evaluated < s.planned)) warnings.push("attrition");
  if (sides.some(repeats)) warnings.push("repeated_seed");
  return warnings;
}

function worst(verdicts: readonly Verdict[]): Verdict {
  return verdicts.includes("violation") ? "violation" : verdicts.includes("incomplete") ? "incomplete" : "passed";
}

/**
 * Pool runs of one definition into one set of treatment statistics.
 *
 * The runs must share the executable design apart from the seed, the variant
 * and the host's manifest entries, so that they sample one system under one
 * plan. The counts are summed, distinct counts patterns across all runs, and
 * the Wilson interval treats every evaluable treatment as an independent
 * trial. verdict is the worst run's. warnings adds repeated_seed when runs
 * share a seed and a fault fires by chance, because their draws then repeat.
 * With bound, assurance states whether the pool rules out a failure rate of
 * bound basis points at confidence basis points, assuming independent trials.
 * A definition that declares its sampling owns that gate (ADR 0027): bound is
 * refused, independent trials are judged by the declared tolerance and the
 * pool's verdict is the assurance's, and scripted trials get none. Runs whose
 * seeds agree modulo 10,000 repeat their draws, so they never make an
 * assurance pass.
 */
export function pool(runs: readonly Run[], options: PoolOptions = {}): Pool {
  const bound = options.bound ?? null;
  const confidence = options.confidence ?? 9500;
  if (bound === null && confidence !== 9500) throw new ValidationError("A confidence needs a bound");
  const checked = pooled(runs);
  const plan = checked[0].design;
  if (plan.sampling !== null && bound !== null) {
    throw new ValidationError(
      `The definition declares ${plan.sampling} sampling and so its own tolerance; pool it without a bound`,
    );
  }
  const stats = summarize(checked);
  const verdicts = checked.map((run) => run.verdict);
  const summary: Pool = {
    runs: checked.length,
    seeds: checked.map((run) => run.design.seed),
    verdicts,
    verdict: worst(verdicts),
    statistics: stats,
    warnings: cautions([checked], [stats]),
  };
  const repeated = residues(checked) < checked.length;
  if (plan.sampling === "independent") {
    const value = assurance(
      plan.tolerance,
      plan.confidence,
      stats.planned,
      stats.evaluated,
      stats.failed,
      null,
      worst(checked.map(arms)),
      repeated,
    );
    return { ...summary, verdict: value.verdict, assurance: value };
  }
  if (bound === null) return summary;
  return {
    ...summary,
    assurance: assurance(
      bound,
      confidence,
      stats.planned,
      stats.evaluated,
      stats.failed,
      stats.distinct,
      summary.verdict,
      repeated,
    ),
  };
}

const BINARY64 = new DataView(new ArrayBuffer(8));

/** m * 2^exponent for a positive m, rounded once to binary64, half to even, subnormals included. */
function scaled(m: bigint, exponent: number): number {
  // binary64 keeps 53 significant bits, and none below 2^-1074.
  const shift = Math.max(0, m.toString(2).length - 53, -1074 - exponent);
  let q = m >> BigInt(shift);
  if (shift > 0) {
    const rest = m - (q << BigInt(shift));
    const half = 1n << BigInt(shift - 1);
    if (rest > half || (rest === half && (q & 1n) === 1n)) q += 1n;
  }
  if (q === 0n) return 0;
  // The value is q * 2^e exactly, with q at most 2^53 after a carry.
  const e = exponent + shift;
  const length = q.toString(2).length;
  const top = length - 1 + e;
  if (top < -1022) {
    BINARY64.setBigUint64(0, q << BigInt(e + 1074));
  } else {
    const significand = length > 53 ? q >> BigInt(length - 53) : q << BigInt(53 - length);
    BINARY64.setBigUint64(0, (BigInt(top + 1023) << 52n) | (significand - (1n << 52n)));
  }
  return BINARY64.getFloat64(0);
}

/** @internal The exact two-sided McNemar p-value: a binomial test on the discordant pairs, rounded once. */
export function mcnemar(b: number, c: number): number {
  const n = b + c;
  let tail = 0n;
  let term = 1n;
  for (let i = 0; i <= Math.min(b, c); i += 1) {
    tail += term;
    term = (term * BigInt(n - i)) / BigInt(i + 1);
  }
  // p = tail * 2^(1 - n), at most 1.
  return Math.min(1, scaled(tail, 1 - n));
}

function keyed(runs: readonly Run[]): Map<string, boolean> {
  const seen = new Map<number, number>();
  const table = new Map<string, boolean>();
  for (const run of runs) {
    const seed = run.design.seed;
    // The k-th run with a seed pairs with the k-th run with it on the other side.
    const k = (seen.get(seed) ?? -1) + 1;
    seen.set(seed, k);
    for (const row of run.results) {
      if (evaluable(run, row)) table.set(`${seed} ${k} ${row.trial}`, row.outcome === "Failed");
    }
  }
  return table;
}

/**
 * Pair each evaluable treatment with the one of the same seed and trial. With
 * attrition an improvement is insufficient, as in the unpaired comparison.
 */
function pairedTables(
  b: ReadonlyMap<string, boolean>,
  a: ReadonlyMap<string, boolean>,
  method: string | null,
  attrition: boolean,
): Paired {
  let n = 0;
  let both = 0;
  let beforeOnly = 0;
  let afterOnly = 0;
  for (const [key, failed] of b) {
    const other = a.get(key);
    if (other === undefined) continue;
    n += 1;
    if (failed && other) both += 1;
    else if (failed) beforeOnly += 1;
    else if (other) afterOnly += 1;
  }
  const neither = n - both - beforeOnly - afterOnly;
  const counts = { pairs: n, both, before_only: beforeOnly, after_only: afterOnly, neither };
  if (n === 0 || method === null) {
    return { ...counts, difference: null, newcombe95: null, mcnemar_p: null, verdict: "insufficient" };
  }
  const diff = (afterOnly - beforeOnly) / n;
  if (method === "exact") {
    const verdict: Change =
      diff > 0 ? "regressed" : diff < 0 && attrition ? "insufficient" : diff < 0 ? "improved" : "unchanged";
    return { ...counts, difference: diff, newcombe95: null, mcnemar_p: null, verdict };
  }
  // Newcombe (1998), paired data, method 10: the two Wilson intervals combined
  // with a continuity-corrected phi correlation.
  const [e, f, g, h] = [both, afterOnly, beforeOnly, neither];
  const p1 = (e + f) / n;
  const p2 = (e + g) / n;
  const [l1, u1] = wilson(e + f, n);
  const [l2, u2] = wilson(e + g, n);
  let numerator = e * h - f * g;
  if (numerator > 0) numerator = Math.max(numerator - n / 2, 0);
  // The product can pass 2^53, so it is exact before its one rounding, as Python computes it.
  const denominator = Number(BigInt(e + f) * BigInt(g + h) * BigInt(e + g) * BigInt(f + h));
  const phi = denominator ? numerator / Math.sqrt(denominator) : 0;
  const [dl1, du1, dl2, du2] = [p1 - l1, u1 - p1, p2 - l2, u2 - p2];
  const low = diff - Math.sqrt(Math.max(0, dl1 * dl1 - 2 * phi * dl1 * du2 + du2 * du2));
  const high = diff + Math.sqrt(Math.max(0, du1 * du1 - 2 * phi * du1 * dl2 + dl2 * dl2));
  const verdict: Change =
    low > 0
      ? "regressed"
      : high < 0 && attrition
        ? "insufficient"
        : high < 0
          ? "improved"
          : "no_detectable_change";
  return { ...counts, difference: diff, newcombe95: [low, high], mcnemar_p: mcnemar(afterOnly, beforeOnly), verdict };
}

function paired(before: readonly Run[], after: readonly Run[], method: string | null, attrition: boolean): Paired {
  return pairedTables(keyed(before), keyed(after), method, attrition);
}

/** @internal The campaign comparison file, paired by the caller's task-cell keys. */
export function campaignComparisonJson(
  name: string,
  beforePlan: string,
  beforeVerdict: string,
  afterPlan: string,
  afterVerdict: string,
  before: ReadonlyMap<string, boolean>,
  after: ReadonlyMap<string, boolean>,
  attrition: boolean,
): string {
  const p = pairedTables(before, after, "newcombe", attrition);
  return pythonJson(
    {
      apiVersion: "perturb.dev/campaign-comparison/v1alpha1",
      name,
      before: { plan: beforePlan, verdict: beforeVerdict },
      after: { plan: afterPlan, verdict: afterVerdict },
      paired: {
        pairs: p.pairs,
        both: p.both,
        before_only: p.before_only,
        after_only: p.after_only,
        neither: p.neither,
        difference: float(p.difference),
        newcombe95: p.newcombe95?.map((x) => new Float(x)) ?? null,
        mcnemar_p: float(p.mcnemar_p),
        verdict: p.verdict,
      },
    },
    "indented",
  );
}

const DIFFERENT = "Compare records made with the same executable experiment definition";

/**
 * Treatment failure-rate change with a Newcombe hybrid score interval.
 *
 * Two runs must come from the same executable design. A side may also be a
 * pool of runs (see pool); pools on both sides must share the design apart
 * from the seed. The interval assumes independent trials. paired pairs each
 * evaluable treatment with the one of the same seed and trial on the other
 * side and adds Newcombe's paired interval and an exact McNemar test.
 * warnings flags evidence that the rates alone hide: a run that stopped
 * early, planned treatments that were never evaluated, or a pool that repeats
 * a seed. A safety failure in after still fails the gate.
 */
export function comparison(before: Run | readonly Run[], after: Run | readonly Run[]): Comparison {
  let left: readonly [Run, ...Run[]];
  let right: readonly [Run, ...Run[]];
  if (before instanceof Run && after instanceof Run) {
    if (executable(before, true) !== executable(after, true)) throw new ValidationError(DIFFERENT);
    left = [before];
    right = [after];
  } else {
    left = pooled(before instanceof Run ? [before] : before);
    right = pooled(after instanceof Run ? [after] : after);
    if (executable(left[0]) !== executable(right[0])) throw new ValidationError(DIFFERENT);
  }
  const b = summarize(left);
  const a = summarize(right);
  const sampling = left[0].design.sampling;
  // A lower rate among fewer treatments than planned is no improvement when
  // the definition declares how its trials sample (ADR 0027).
  const attrition = sampling !== null && [b, a].some((s) => s.evaluated < s.planned);
  let difference: number | null = null;
  let interval: [number, number] | null = null;
  let verdict: Change = "insufficient";
  let method: "exact" | "newcombe" | null = null;
  const warnings = cautions([left, right], [b, a]);
  const [n0, k0, n1, k1] = [b.evaluated, b.failed, a.evaluated, a.failed];
  if (n0 && n1) {
    const p0 = k0 / n0;
    const p1 = k1 / n1;
    const diff = p1 - p0;
    difference = diff;
    if (sampling === null ? b.distinct <= 1 && a.distinct <= 1 : sampling === "scripted") {
      method = "exact";
      verdict = diff > 0 ? "regressed" : diff < 0 ? "improved" : "unchanged";
    } else {
      const [l0, u0] = wilson(k0, n0);
      const [l1, u1] = wilson(k1, n1);
      // Squares are products: IEEE 754 rounds a product correctly on every
      // platform, while a pow need not, so the interval keeps the same bits everywhere.
      const [dl1, du0, du1, dl0] = [p1 - l1, u0 - p0, u1 - p1, p0 - l0];
      const low = diff - Math.sqrt(dl1 * dl1 + du0 * du0);
      const high = diff + Math.sqrt(du1 * du1 + dl0 * dl0);
      method = "newcombe";
      interval = [low, high];
      verdict = low > 0 ? "regressed" : high < 0 ? "improved" : "no_detectable_change";
    }
  }
  if (attrition && verdict === "improved") verdict = "insufficient";
  return {
    before: b,
    after: a,
    difference,
    newcombe95: interval,
    verdict,
    method,
    warnings,
    paired: paired(left, right, method, attrition),
    ...(left[0].registered !== null && right[0].registered !== null
      ? { registered: registeredChange(left[0].registered, right[0].registered) }
      : {}),
  };
}

function comparisonValue(change: Comparison): object {
  const p = change.paired;
  return {
    before: statisticsValue(change.before),
    after: statisticsValue(change.after),
    difference: float(change.difference),
    newcombe95: change.newcombe95?.map((x) => new Float(x)) ?? null,
    verdict: change.verdict,
    method: change.method,
    warnings: change.warnings,
    paired: {
      pairs: p.pairs,
      both: p.both,
      before_only: p.before_only,
      after_only: p.after_only,
      neither: p.neither,
      difference: float(p.difference),
      newcombe95: p.newcombe95?.map((x) => new Float(x)) ?? null,
      mcnemar_p: float(p.mcnemar_p),
      verdict: p.verdict,
    },
    ...(change.registered !== undefined ? { registered: change.registered } : {}),
  };
}

/** The comparison as Python's json.dumps writes it. */
export function comparisonJson(change: Comparison, layout: Layout = "spaced"): string {
  return pythonJson(comparisonValue(change), layout);
}

function poolJson(summary: Pool, version: string): string {
  return evidenceJson(
    version,
    {
      runs: summary.runs,
      seeds: summary.seeds,
      verdicts: summary.verdicts,
      verdict: summary.verdict,
      statistics: statisticsValue(summary.statistics),
      warnings: summary.warnings,
      ...(summary.assurance === undefined ? {} : { assurance: summary.assurance }),
    },
    "indented",
  );
}

/**
 * A fact check or an attested check, and what the row's facts decided for it
 * (ADR 0026, ADR 0028).
 */
function obligation(c: Check, number: number, row: Trial, design: Experiment): string {
  let rule: string;
  if (c.kind === "attested") {
    rule = `${design.profile?.name ?? "profile"} ${c.name}`;
  } else if (c.kind === "count") {
    rule = `count ${c.role}` + (c.per?.length ? ` per ${c.per.join(", ")}` : "");
    for (const [name, limit] of [["min", c.min], ["max", c.max]] as const) {
      if (limit !== null) rule += ` ${name} ${limit}`;
    }
  } else if (c.kind === "reconciled") {
    rule = `reconciled ${c.role} with ${c.operation}`;
  } else {
    rule = `permits ${(c.consume ?? []).join(", ")} by ${(c.grant ?? []).join(", ")}`;
    if (c.revoke?.length) rule += `, revoked by ${c.revoke.join(", ")}`;
    if (c.scope?.length) rule += ` per ${c.scope.join(", ")}`;
  }
  if (c.closed) rule += `, closed by ${c.closed}`;
  const order = design.checks.slice(0, number - 1).filter((d) => DECIDED.has(d.kind)).length;
  const decision = row.decisions[order];
  if (decision === undefined) return rule;
  const fact = (n: number): string => {
    const f = row.facts[n - 1];
    return n > 0 && f !== undefined ? `fact ${n} (${f.role})` : "";
  };
  let detail = `${rule}: ${decision.reason}`;
  if (fact(decision.fact)) detail += ` at ${fact(decision.fact)}`;
  if (fact(decision.reference)) detail += `, after ${fact(decision.reference)}`;
  return detail;
}

/** One line per non-passing arm: the outcome and what each issue means. */
export function explain(row: Trial, design: Experiment): string {
  const parts = [`trial ${row.trial} ${row.arm}: ${row.outcome}`];
  for (const issue of row.issues) {
    const dash = issue.indexOf("-");
    const kind = dash < 0 ? issue : issue.slice(0, dash);
    const suffix = dash < 0 ? "" : issue.slice(dash + 1);
    const number = Number(suffix);
    if ((kind === "check" || kind === "missing") && number > design.checks.length) {
      parts.push(`${issue} (an unnamed 0.1.0 evaluator)`);
    } else if (kind === "check" || kind === "missing") {
      const c = design.checks[number - 1] as Check;
      let detail: string;
      if (c.kind === "max" || c.kind === "min") {
        const seen = row.metrics.get(String(c.metric));
        const rule = `${c.kind} ${c.metric} ${c.limit}`;
        detail = seen === undefined ? rule : `${rule}, observed ${seen}`;
      } else if (c.kind === "agrees" || c.kind === "changed") {
        const observed = row.metrics.get(String(c.metric));
        const reference = row.metrics.get(String(c.reference));
        detail =
          `${c.kind} ${c.metric}=${observed ?? "unknown"}, ` +
          `reference ${c.reference}=${reference ?? "unknown"}`;
        if (
          c.kind === "changed" &&
          row.arm === "treatment" &&
          observed !== undefined &&
          observed === reference
        ) {
          detail += ", no observed change";
        }
      } else if (c.kind === "evaluator") {
        detail = `evaluator ${c.name}`;
      } else if (c.kind === "committed") {
        const named = row.metrics.get(String(c.metric)) ?? "unknown";
        const of = (kind: string): number[] =>
          row.events.filter((e) => e.kind === kind && e.name === c.operation).map((e) => e.call);
        const unknown = of("unknown");
        detail =
          `committed ${c.operation} names call ${c.metric}=${named}, ` +
          `committed by ${of("commit").join(", ") || "none"}` +
          (unknown.length ? `, unknown ${unknown.join(", ")}` : "");
      } else if (c.kind === "calls") {
        const by = c.agent !== null ? ` by ${c.agent}` : "";
        detail = `calls ${c.operation}${by} max ${c.max}, observed ${callsMade(c, row.events)}`;
      } else if (c.kind === "require") {
        detail = `require ${c.event}`;
      } else if (c.kind === "before") {
        detail = `${c.prior} before ${c.event}`;
      } else if (DECIDED.has(c.kind)) {
        detail = obligation(c, number, row, design);
      } else {
        detail = `${c.then} within ${c.steps} steps of ${c.event}`;
      }
      parts.push(`${issue} (${detail})`);
    } else if (kind === "miss") {
      const f = design.faults[number - 1] as Fault;
      parts.push(`${issue} (${f.kind} on ${f.domain || f.operation} never fired)`);
    } else if (kind === "unexposed") {
      const f = design.faults[number - 1] as Fault;
      const states = row.events
        .filter((e) => e.kind === "inject" && e.rule === number)
        .map((e) => e.exposure);
      const counts = ["ineffective", "unknown"]
        .filter((state) => states.includes(state))
        .map((state) => `${states.filter((s) => s === state).length} ${state}`)
        .join(", ");
      // A late request that never completed is still a timeout.
      const hint = f.kind === "late" ? "; call settle() before measuring" : "";
      parts.push(`${issue} (${f.kind} on ${f.operation} never applied: ${counts}${hint})`);
    } else {
      parts.push(issue);
    }
  }
  return parts.join(" ");
}

/** 0 passed, 1 a check was violated, 3 evidence is incomplete (2 is bad input), for a run or an exploration. */
export function exitCode(result: { readonly verdict: Verdict }): number {
  return { passed: 0, violation: 1, incomplete: 3 }[result.verdict];
}

/** Where a writer's SARIF log locates its results (ADR 0082); without sarif it writes none. */
export interface SarifOptions {
  /** The path the command line was given, as the artifact of every result. */
  readonly sarif?: string;
}

/**
 * Files a writer removes when its own set lacks them, so a folder reused for
 * another kind of output keeps no stale comparison.
 */
const DERIVED = ["comparison.json", "pool.json", "changes.json", "changes.xml", "changes.html"];

/** The SARIF logs, which a writer writes only when asked and removes otherwise (ADR 0082). */
const SARIF_LOGS = ["report.sarif", "explore.sarif", "changes.sarif"];

const PLACEHOLDER = "__PERTURB_DATA__";

function attribute(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("\r", "&#13;")
    .replaceAll("\n", "&#10;")
    .replaceAll("\t", "&#09;");
}

function element(tag: string, attributes: [string, string][], text = "", children = ""): string {
  const attrs = attributes.map(([k, v]) => ` ${k}="${attribute(v)}"`).join("");
  if (!text && !children) return `<${tag}${attrs} />`;
  const body = text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  return `<${tag}${attrs}>${body}${children}</${tag}>`;
}

function junit(after: Run): string {
  const value = after.assurance;
  // The arms already report violations and missing evidence; the assurance
  // adds an error only for a gate they cannot show (ADR 0027).
  const gate = value !== null && (value.reason === "no_tolerance" || value.reason === "too_few");
  const counts: [string, string][] = [
    ["tests", String(after.results.length + Number(value !== null))],
    ["failures", String(after.results.filter((r) => r.outcome === "Failed").length)],
    [
      "errors",
      String(
        after.results.filter((r) => r.outcome !== "Passed" && r.outcome !== "Failed").length +
          Number(gate),
      ),
    ],
  ];
  if (value !== null) counts.push(["skipped", String(Number(value.verdict !== "passed" && !gate))]);
  let cases = "";
  for (const row of after.results) {
    const named: [string, string][] = [
      ["classname", after.target],
      ["name", `${row.trial}-${row.arm}`],
    ];
    // A violation is a failure; missing evidence or a stopped arm is an error.
    const inner =
      row.outcome === "Passed"
        ? ""
        : element(row.outcome === "Failed" ? "failure" : "error", [["message", row.outcome]], row.issues.join(", "));
    cases += element("testcase", named, "", inner);
  }
  if (value !== null) {
    const inner =
      value.verdict === "passed"
        ? ""
        : element(gate ? "error" : "skipped", [["message", String(value.reason)]], assuranceText(value));
    cases += element(
      "testcase",
      [
        ["classname", after.target],
        ["name", "assurance"],
      ],
      "",
      inner,
    );
  }
  return (
    "<?xml version='1.0' encoding='utf-8'?>\n" +
    element("testsuite", [["name", after.name], ...counts], "", cases)
  );
}

/**
 * Replace each output file whole, and remove stale derived files this set
 * lacks, so a reused folder never mixes evidence from two invocations.
 */
function publish(directory: string, outputs: ReadonlyMap<string, string>, remove: readonly string[] = []): void {
  const token = `${process.pid}.${randomBytes(4).toString("hex")}`;
  const staged: [string, string][] = [];
  try {
    for (const [name, content] of outputs) {
      const temporary = join(directory, `.${name}.${token}.tmp`);
      // Python writes text with the platform's line endings.
      writeFileSync(temporary, content.replaceAll("\n", EOL), "utf8");
      staged.push([temporary, join(directory, name)]);
    }
    for (const derived of [...DERIVED, ...SARIF_LOGS]) {
      if (!outputs.has(derived)) rmSync(join(directory, derived), { force: true });
    }
    for (const [temporary, final] of staged) replaceFile(temporary, final);
    for (const stale of remove) rmSync(stale, { force: true });
  } catch (error) {
    for (const [temporary] of staged) rmSync(temporary, { force: true });
    throw error;
  }
}

/**
 * Windows refuses to replace a file while another process holds it open
 * without delete sharing, as a virus scanner or a search indexer may for a
 * moment after it was written. Such a replace is tried again after each of
 * these waits, in milliseconds, 1,270 ms in all; elsewhere it fails at once.
 */
export const REPLACE_WAITS: readonly number[] = [10, 20, 40, 80, 160, 320, 640];

/** Replace `final` by `temporary` whole, waiting out a brief hold. */
export function replaceFile(
  temporary: string,
  final: string,
  move: (from: string, to: string) => void = renameSync,
  sleep: (ms: number) => void = (ms) => void Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms),
  windows: boolean = process.platform === "win32",
): void {
  for (let attempt = 0; ; attempt++) {
    try {
      move(temporary, final);
      return;
    } catch (error) {
      // Access denied or a sharing violation, as Python's PermissionError.
      const code = (error as NodeJS.ErrnoException).code;
      const held = code === "EPERM" || code === "EACCES" || code === "EBUSY";
      if (!windows || attempt >= REPLACE_WAITS.length || !held) {
        throw error;
      }
      sleep(REPLACE_WAITS[attempt]!);
    }
  }
}

/** A template beside this module, read as Python reads text, with universal newlines. */
function template(name: string): string {
  const text = readFileSync(new URL(`./${name}`, import.meta.url), "utf8").replace(/\r\n?/g, "\n");
  if (text.split(PLACEHOLDER).length !== 2) {
    throw new ValidationError("Report template is incomplete; reinstall Perturb");
  }
  return text;
}

/**
 * A path as Python's str(pathlib.Path(path)) writes it: the platform's
 * separator, without "." segments or repeated separators, but with "..".
 */
export function pathlib(path: string): string {
  const text = sep === "\\" ? path.replaceAll("/", "\\") : path;
  const root = sep === "/" && /^\/\/(?!\/)/.test(text) ? "//" : parsePath(text).root;
  const parts = text
    .slice(root.length)
    .split(sep)
    .filter((part) => part !== "" && part !== ".");
  return root + parts.join(sep) || ".";
}

/** As Python's str(pathlib.Path(directory) / name). */
export function child(directory: string, name: string): string {
  const base = pathlib(directory);
  if (base === ".") return name;
  return base.endsWith(sep) || /^[A-Za-z]:$/.test(base) ? base + name : base + sep + name;
}

/** What a writer puts in a folder; see {@link claim}. */
export type Output = "report" | "exploration" | "pool" | "comparison" | "semantic" | "campaign";

/** The largest perturb.dev/v2 run.json and explore.json a semantic command writes. */
const SEMANTIC_LIMITS: Readonly<Record<string, number>> = {
  "run.json": 4 * 1024 * 1024,
  "explore.json": 2 * 4 * 1024 * 1024 + 65536,
};

/**
 * What each output refuses: a file of any kind, only a perturb.dev/v2 one, or
 * only one of another command.
 */
const CLAIMS: Readonly<Record<Output, readonly (readonly [string, string, "any" | "v2" | "other"])[]>> = {
  campaign: [
    ["run.json", "run.json", "any"],
    ["explore.json", "explore.json", "any"],
    ["pool.json", "pool.json", "any"],
    ["comparison.json", "comparison.json", "any"],
    ["changes.json", "changes.json", "any"],
    ["changes.xml", "changes.xml", "any"],
    ["changes.html", "changes.html", "any"],
  ],
  report: [
    ["explore.json", "explore.json", "any"],
    ["a semantic run.json", "run.json", "v2"],
  ],
  exploration: [
    ["run.json", "run.json", "any"],
    ["pool.json", "pool.json", "any"],
    ["a semantic explore.json", "explore.json", "v2"],
  ],
  pool: [
    ["a run record", "run.json", "any"],
    ["an exploration", "explore.json", "any"],
  ],
  comparison: [
    ["run.json", "run.json", "any"],
    ["pool.json", "pool.json", "any"],
    ["explore.json", "explore.json", "any"],
  ],
  semantic: [
    ["run.json of another command", "run.json", "other"],
    ["explore.json of another command", "explore.json", "other"],
    ["pool.json", "pool.json", "any"],
    ["changes.json", "changes.json", "any"],
  ],
};

/**
 * @internal Whether the file is a perturb.dev/v2 document within the size limit
 * of name, run.json or explore.json; a file that cannot be read or parsed as a
 * JSON object is not.
 */
export function isSemantic(path: string, name: string): boolean {
  const limit = SEMANTIC_LIMITS[name] as number;
  let document: unknown;
  try {
    const descriptor = openSync(path, "r");
    let buffer = Buffer.alloc(0);
    let read = 0;
    try {
      buffer = Buffer.alloc(Math.min(fstatSync(descriptor).size, limit) + 1);
      for (let n = 1; n > 0 && read < buffer.length; read += n) {
        n = readSync(descriptor, buffer, read, buffer.length - read, null);
      }
    } finally {
      closeSync(descriptor);
    }
    if (read > limit) return false;
    // A fatal decoder refuses bytes that are not UTF-8 and drops a byte order mark.
    document = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer.subarray(0, read)));
  } catch {
    return false;
  }
  return (
    typeof document === "object" &&
    document !== null &&
    (document as Record<string, unknown>)["apiVersion"] === "perturb.dev/v2"
  );
}

/**
 * Refuse directory when it holds another command's evidence that writing
 * output there would mix with or remove. Each writer calls this first, and
 * each command line calls it before it runs or reads anything, so a refused
 * folder costs no work. output is "report", "exploration", "pool",
 * "comparison", "campaign" or "semantic", a perturb.dev/v2 run or search, which refuses
 * the other outputs and is refused by them in turn.
 */
export function claim(directory: string, output: Output): void {
  if (!Object.hasOwn(CLAIMS, output)) throw new ValidationError(`Unknown output ${JSON.stringify(output)}`);
  if (output !== "campaign" && existsSync(join(directory, "campaign.json"))) {
    throw new ValidationError(`${directory} holds campaign.json; write the ${output} to another folder`);
  }
  for (const [what, name, kind] of CLAIMS[output]) {
    const path = join(directory, name);
    if (existsSync(path) && (kind === "any" || (kind === "v2") === isSemantic(path, name))) {
      const noun = output === "semantic" ? "semantic result" : output;
      throw new ValidationError(`${directory} holds ${what}; write the ${noun} to another folder`);
    }
  }
}

function fileDigest(path: string): string {
  const hash = createHash("sha256");
  const chunk = Buffer.alloc(64 * 1024);
  const fd = openSync(path, "r");
  try {
    let remaining = RECORD_LIMIT;
    for (;;) {
      const n = readSync(fd, chunk, 0, Math.min(chunk.length, remaining + 1), null);
      if (n === 0) return hash.digest("hex");
      if (n > remaining) throw new ValidationError("Campaign input too large");
      hash.update(chunk.subarray(0, n));
      remaining -= n;
    }
  } finally {
    closeSync(fd);
  }
}

/** @internal Check both before reading evidence and immediately before publishing. */
export function claimCampaign(directory: string, inputs: readonly string[]): void {
  claim(directory, "campaign");
  // stat follows symlinks; file identity also catches hard links and alternate path spellings.
  const destination = join(directory, "campaign.json");
  const output = statSync(destination, { bigint: true, throwIfNoEntry: false });
  if (output === undefined) return;
  let digest: string | undefined;
  for (const path of inputs) {
    const input = statSync(path, { bigint: true });
    const sameFile = input.dev === output.dev && input.ino === output.ino;
    if (!sameFile && input.size !== output.size) continue;
    // Refuse independent copies too, as on platforms without portable file identity.
    if (sameFile || fileDigest(path) === (digest ??= fileDigest(destination))) {
      throw new ValidationError("campaign.json would replace a campaign input; write to another folder");
    }
  }
}

/** @internal Publish only a complete verification, replacing the result whole. */
export function reportCampaign(directory: string, result: JsonObject, inputs: readonly string[]): void {
  const outputs = new Map([["campaign.json", JSON.stringify(result)]]);
  mkdirSync(directory, { recursive: true });
  claimCampaign(directory, inputs);
  publish(directory, outputs);
}

/** @internal Publish a standalone campaign comparison after its output has been claimed. */
export function reportCampaignComparison(directory: string, content: string): void {
  mkdirSync(directory, { recursive: true });
  publish(directory, new Map([["comparison.json", content]]));
}

/**
 * @internal Write a perturb.dev/v2 run or search: its findings and record,
 * then report.html with the summary the command prints. A run's or search's
 * outputs that this one lacks are removed, so a reused folder never mixes
 * the two.
 */
export function reportSemantic(directory: string, outputs: Map<string, string>, summary: string): void {
  const page = readFileSync(new URL("./semantic.html", import.meta.url), "utf8").replace(/\r\n?/g, "\n");
  // As Python's html.escape: & first, then the characters markup and attributes treat specially.
  const escaped = summary
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#x27;");
  outputs.set("report.html", page.replaceAll("__SUMMARY__", () => escaped));
  claim(directory, "semantic");
  mkdirSync(directory, { recursive: true });
  const obsolete = [
    "run.json",
    "explore.json",
    "stats.json",
    "junit.xml",
    ...readdirSync(directory).filter((name) => /^finding-[0-9]+\.json$/.test(name)),
  ];
  publish(
    directory,
    outputs,
    obsolete.filter((name) => !outputs.has(name)).map((name) => join(directory, name)),
  );
}

/**
 * Write report.html, junit.xml, stats.json, run.json and, with before,
 * comparison.json, and with options.sarif, report.sarif with each result
 * located at that path. Each file is replaced whole; a stale comparison, pool
 * or SARIF log is removed. A folder that holds an exploration or a semantic
 * run is refused rather than mixed.
 */
export function report(
  after: Run,
  directory: string,
  before: Run | null = null,
  options: SarifOptions = {},
): void {
  const change = before === null ? null : comparison(before, after);
  claim(directory, "report");
  mkdirSync(directory, { recursive: true });
  const page = template("report.html");
  const document = after.document();
  const embedded = evidenceJson(
    after.apiVersion,
    {
      before: before === null ? null : before.document(),
      after: document,
      comparison: change === null ? null : comparisonValue(change),
    },
    "compact",
  ).replaceAll("<", "\\u003c");
  const outputs = new Map([
    ["report.html", page.replace(PLACEHOLDER, () => embedded)],
    ["junit.xml", junit(after)],
    ["stats.json", evidenceJson(after.apiVersion, statisticsValue(statistics(after)), "indented")],
  ]);
  if (change !== null) {
    outputs.set("comparison.json", evidenceJson(after.apiVersion, comparisonValue(change), "indented"));
  }
  if (options.sarif !== undefined) outputs.set("report.sarif", sarif(runSarif(after), options.sarif));
  // The record goes last: it is the evidence the other files are derived from.
  outputs.set("run.json", evidenceJson(after.apiVersion, document, "compact"));
  publish(directory, outputs);
}

/**
 * Write pool.json for after and, with before, comparison.json for the two
 * pools. A folder that holds a run record or an exploration is refused rather
 * than mixed. bound and confidence add the assurance, as in pool.
 */
export function reportPool(
  after: readonly Run[],
  directory: string,
  before: readonly Run[] | null = null,
  options: PoolOptions = {},
): Pool {
  const summary = pool(after, options);
  const change = before === null ? null : comparison(before, after);
  claim(directory, "pool");
  mkdirSync(directory, { recursive: true });
  const version = (after[0] as Run).apiVersion;
  const outputs = new Map([["pool.json", poolJson(summary, version)]]);
  if (change !== null) outputs.set("comparison.json", evidenceJson(version, comparisonValue(change), "indented"));
  publish(directory, outputs);
  return summary;
}

/**
 * finding-N.json as run reads it: canonical for perturb.dev/v3; else
 * indented when the file, with the platform's line ends, holds at most the
 * 64 KiB a definition may take, else compact. A finding that does not fit even
 * compact is refused (#62).
 */
function findingJson(plan: Experiment, number: number): string {
  const definition = orderedDefinition(plan.definition());
  const indented = evidenceJson(plan.apiVersion, definition, "indented");
  if (indented.length + (indented.split("\n").length - 1) * (EOL.length - 1) <= 65536) return indented;
  const compact = evidenceJson(plan.apiVersion, definition, "compact");
  if (compact.length > 65536) {
    throw new ValidationError(
      `Finding ${number} takes ${compact.length} bytes even compact, and run reads a definition of at most 65,536; ` +
        "nothing was written",
    );
  }
  return compact;
}

/**
 * Write explore.json, a standalone explore.html, junit.xml, a JUnit report in
 * which each finding fails, and finding-N.json, one minimal definition that
 * reproduces each finding. Each file is replaced whole and finding files of an
 * earlier exploration are removed. A folder that holds a run record, a pool or
 * a semantic search is refused rather than mixed, and a finding that run could
 * not read is refused before anything is written. The JSON files of a
 * perturb.dev/v3 exploration are canonical (ADR 0080). With options.sarif,
 * explore.sarif states the same with each result located at that path.
 */
export function reportExploration(exploration: Exploration, directory: string, options: SarifOptions = {}): void {
  claim(directory, "exploration");
  const page = template("explore.html");
  const outputs = new Map(exploration.findings.map((plan, n) => [`finding-${n + 1}.json`, findingJson(plan, n + 1)]));
  mkdirSync(directory, { recursive: true });
  const document = exploration.document();
  const version = exploration.design.apiVersion;
  const compact = evidenceJson(version, document, "compact");
  outputs.set("explore.html", page.replace(PLACEHOLDER, () => compact.replaceAll("<", "\\u003c")));
  outputs.set("junit.xml", explorationJunit(exploration));
  if (options.sarif !== undefined) outputs.set("explore.sarif", sarif(explorationSarif(exploration), options.sarif));
  outputs.set("explore.json", evidenceJson(version, document, "indented"));
  const stale = readdirSync(directory)
    .filter((name) => /^finding-[0-9]+\.json$/.test(name) && !outputs.has(name))
    .map((name) => join(directory, name));
  publish(directory, outputs, stale);
}

/** One exploration of a SearchComparison, in brief. */
export interface SearchSide {
  readonly variant: string;
  readonly depth: number;
  readonly budget: number;
  readonly work?: number;
  readonly control: Verdict;
  readonly complete: boolean;
  readonly halt?: SearchHalt;
  readonly verdict: Verdict;
  readonly candidates: number;
  readonly findings: number;
}

/**
 * A fault set that violated a check in one exploration, and how the other one
 * judged it: violation, passed, incomplete, ineffective or "not run". finding
 * numbers it among the findings (finding-N.json) of the later exploration for
 * a new, persisting, masked or unsearched finding, else of the earlier one;
 * issues are that candidate's. by, for a masked finding only, numbers the
 * earlier findings it contains.
 */
export interface SearchChange {
  readonly finding: number;
  readonly faults: readonly JsonObject[];
  readonly issues: readonly string[];
  readonly before: string;
  readonly after: string;
  readonly earlier?: { readonly finding: number; readonly faults: readonly JsonObject[] };
  readonly by?: readonly number[];
}

/**
 * A call the earlier search placed faults on after faults (none for the
 * control) that the later search made in only trials of its arms there: the
 * k-th invocation of operation by agent.
 */
export interface LostCall {
  readonly faults: readonly JsonObject[];
  readonly operation: string;
  readonly agent: string;
  readonly invocation: number;
  readonly trials: number;
}

/**
 * A host's manifest entry that differs between two searches; null where one side has no such entry. The perturb.*
 * entries describe the SDK, not the system, and are never compared.
 */
export interface ManifestChange {
  readonly entry: string;
  readonly before: string | null;
  readonly after: string | null;
}

/**
 * What changed between two searches of one definition (ADR 0039, #53), with
 * what their hosts registered and recorded differently (ADR 0052), which
 * never decides the verdict.
 */
export interface SearchComparison {
  readonly name: string;
  readonly target: string;
  readonly before: SearchSide;
  readonly after: SearchSide;
  readonly verdict: Verdict;
  readonly new: readonly SearchChange[];
  readonly persisting: readonly SearchChange[];
  readonly moved: readonly SearchChange[];
  readonly masked: readonly SearchChange[];
  readonly unsearched: readonly SearchChange[];
  readonly fixed: readonly SearchChange[];
  readonly unresolved: readonly SearchChange[];
  readonly lost: readonly LostCall[];
  readonly reasons: readonly string[];
  readonly registered: RegisteredChange;
  readonly manifest: readonly ManifestChange[];
}

function side(e: Exploration): SearchSide {
  return {
    variant: e.variant,
    depth: e.depth,
    budget: e.budget,
    ...(e.work !== null ? { work: e.work } : {}),
    control: e.control,
    complete: e.complete,
    ...(e.halt !== null ? { halt: e.halt } : {}),
    verdict: e.verdict,
    candidates: e.candidates.length,
    findings: e.candidates.filter((c) => c.verdict === "violation").length,
  };
}

function faultKeys(faults: readonly Fault[]): Set<string> {
  return new Set(
    faults.map((f) =>
      JSON.stringify([
        f.operation,
        f.kind,
        f.agent,
        f.invocation,
        f.ms,
        f.value,
        f.start,
        f.limit,
        f.domain,
        f.until,
        f.calls,
      ]),
    ),
  );
}

function faultSet(faults: readonly Fault[]): string {
  return JSON.stringify([...faultKeys(faults)].sort());
}

function subset(part: ReadonlySet<string>, whole: ReadonlySet<string>): boolean {
  return [...part].every((key) => whole.has(key));
}

/** The checks a finding broke: its check-N and unhandled issues. */
function broken(c: Candidate): Set<string> {
  return new Set(c.issues.filter((i) => i.startsWith("check-") || i === "unhandled"));
}

interface ControlCall {
  readonly operation: string;
  readonly agent: string;
  readonly invocation: number;
}

interface CallPair {
  readonly before: number;
  readonly after: number;
}

interface CallAlignment {
  readonly before: readonly ControlCall[];
  readonly after: readonly ControlCall[];
  readonly beforePositions: ReadonlyMap<string, number>;
  readonly afterPositions: ReadonlyMap<string, number>;
  readonly longest: number;
  readonly gaps: Map<string, number>;
}

function controlCalls(e: Exploration): ControlCall[] | null {
  const first = e.boundary?.baseline[0];
  if (first === undefined) return null;
  const calls: ControlCall[] = [];
  const invocations = new Map<string, number>();
  for (const event of first.events) {
    if (event.kind !== "call") continue;
    const key = JSON.stringify([event.name, event.agent]);
    const invocation = (invocations.get(key) ?? 0) + 1;
    invocations.set(key, invocation);
    calls.push({ operation: event.name, agent: event.agent, invocation });
  }
  return calls;
}

function callKey(operation: string, agent: string, invocation: number): string {
  return JSON.stringify([operation, agent, invocation]);
}

function callPositions(calls: readonly ControlCall[]): Map<string, number> {
  return new Map(calls.map((call, position) => [callKey(call.operation, call.agent, call.invocation), position]));
}

function callAlignment(before: Exploration, after: Exploration): CallAlignment | null {
  if (before.boundary === null || after.boundary === null) return null;
  const left = controlCalls(before);
  const right = controlCalls(after);
  if (left === null || right === null) return null;
  return {
    before: left,
    after: right,
    beforePositions: callPositions(left),
    afterPositions: callPositions(right),
    longest: lcsLength(left, right),
    gaps: new Map(),
  };
}

function faultShape(fault: Fault): string {
  return JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.value, fault.calls]);
}

function lcsLength(
  before: readonly ControlCall[],
  after: readonly ControlCall[],
  leftStart = 0,
  leftEnd = before.length,
  rightStart = 0,
  rightEnd = after.length,
): number {
  const row = new Uint32Array(rightEnd - rightStart + 1);
  for (let i = leftStart; i < leftEnd; i += 1) {
    const left = before[i] as ControlCall;
    let diagonal = 0;
    for (let j = 1; j <= rightEnd - rightStart; j += 1) {
      const above = row[j] as number;
      const right = after[rightStart + j - 1] as ControlCall;
      row[j] =
        left.operation === right.operation && left.agent === right.agent
          ? diagonal + 1
          : Math.max(above, row[j - 1] as number);
      diagonal = above;
    }
  }
  return row[rightEnd - rightStart] as number;
}

/**
 * Whether the fault pairs can all occur in one longest common subsequence.
 * Repeated faults on one call retain their multiplicity but share one
 * position pair for the gap calculation.
 */
function fitsLcs(alignment: CallAlignment, pairs: readonly CallPair[]): boolean {
  if (pairs.length === 0) return false;
  const unique = new Map<string, CallPair>();
  for (const pair of pairs) {
    const left = alignment.before[pair.before];
    const right = alignment.after[pair.after];
    if (
      left === undefined ||
      right === undefined ||
      left.operation !== right.operation ||
      left.agent !== right.agent
    ) {
      return false;
    }
    unique.set(`${String(pair.before)}:${String(pair.after)}`, pair);
  }
  const ordered = [...unique.values()].sort((a, b) => a.before - b.before || a.after - b.after);
  for (let i = 1; i < ordered.length; i += 1) {
    const prior = ordered[i - 1] as CallPair;
    const current = ordered[i] as CallPair;
    if (current.before <= prior.before || current.after <= prior.after) return false;
  }

  let covered = 0;
  let left = -1;
  let right = -1;
  for (const pair of ordered) {
    const key = `${String(left + 1)}:${String(pair.before)}:${String(right + 1)}:${String(pair.after)}`;
    let gap = alignment.gaps.get(key);
    if (gap === undefined) {
      gap = lcsLength(alignment.before, alignment.after, left + 1, pair.before, right + 1, pair.after);
      alignment.gaps.set(key, gap);
    }
    covered += gap + 1;
    left = pair.before;
    right = pair.after;
  }
  const tailKey = `${String(left + 1)}:${String(alignment.before.length)}:${String(right + 1)}:${String(alignment.after.length)}`;
  let tail = alignment.gaps.get(tailKey);
  if (tail === undefined) {
    tail = lcsLength(
      alignment.before,
      alignment.after,
      left + 1,
      alignment.before.length,
      right + 1,
      alignment.after.length,
    );
    alignment.gaps.set(tailKey, tail);
  }
  return covered + tail === alignment.longest;
}

function faultMultiset(candidate: Candidate): string {
  return JSON.stringify(candidate.faults.map(faultShape).sort());
}

function movedAlignment(
  earlier: Candidate,
  later: Candidate,
  alignment: CallAlignment,
): boolean {
  if (earlier.faults.length !== later.faults.length || earlier.faults.length === 0) return false;
  const oldGroups = new Map<string, Fault[]>();
  const newGroups = new Map<string, Fault[]>();
  for (const fault of earlier.faults) oldGroups.set(faultShape(fault), [...(oldGroups.get(faultShape(fault)) ?? []), fault]);
  for (const fault of later.faults) newGroups.set(faultShape(fault), [...(newGroups.get(faultShape(fault)) ?? []), fault]);
  if (
    oldGroups.size !== newGroups.size ||
    [...oldGroups].some(([shape, faults]) => newGroups.get(shape)?.length !== faults.length)
  ) {
    return false;
  }

  const pairs: CallPair[] = [];
  for (const [shape, oldFaults] of oldGroups) {
    const newFaults = [...(newGroups.get(shape) as Fault[])];
    const order = (a: Fault, b: Fault): number => (a.invocation ?? -1) - (b.invocation ?? -1);
    const orderedOld = [...oldFaults].sort(order);
    newFaults.sort(order);
    for (let i = 0; i < orderedOld.length; i += 1) {
      const oldFault = orderedOld[i] as Fault;
      const newFault = newFaults[i] as Fault;
      const oldPosition =
        oldFault.invocation === null
          ? undefined
          : alignment.beforePositions.get(callKey(oldFault.operation, oldFault.agent ?? "", oldFault.invocation));
      const newPosition =
        newFault.invocation === null
          ? undefined
          : alignment.afterPositions.get(callKey(newFault.operation, newFault.agent ?? "", newFault.invocation));
      if (
        oldPosition === undefined ||
        newPosition === undefined ||
        oldFault.invocation === null ||
        newFault.invocation === null
      ) {
        return false;
      }
      pairs.push({ before: oldPosition, after: newPosition });
    }
  }
  return fitsLcs(alignment, pairs);
}

function invocationTuple(candidate: Candidate): number[] {
  return candidate.faults.map((fault) => fault.invocation ?? 0);
}

function compareInvocationTuples(a: Candidate, b: Candidate): number {
  const left = invocationTuple(a);
  const right = invocationTuple(b);
  for (let i = 0; i < Math.min(left.length, right.length); i += 1) {
    if (left[i] !== right[i]) return (left[i] as number) - (right[i] as number);
  }
  return left.length - right.length;
}

function plural(n: number, one: string, many: string): string {
  return `${String(n)} ${n === 1 ? one : many}`;
}

/**
 * The findings of after against those of before, two explorations of the
 * same executable definition, matched by their exact fault sets (ADR 0039,
 * #53). A finding of after whose fault set violated a check in before is
 * persisting when it breaks no check the earlier finding did not, and new
 * otherwise. One whose set before did not run is masked when the set
 * contains earlier findings (by): the earlier search skipped it as their
 * superset. A failure that lasts from a call contains the fail at the call
 * before listed at that ordinal after the same faults (#76). It is unsearched
 * when before could not cover it: the set has more faults than its depth or a
 * kind it did not register, a budget or a stop ended it, or one of its
 * incomplete candidates is the set or a part of it.
 * Any other finding of after is new. A finding of before is fixed when after
 * ran its fault set and passed, and unresolved when after left it incomplete
 * or ineffective or did not run it. A call that before placed faults on after
 * some fault set (or none) is lost when after made it in only some of its
 * arms after the same set; a call after no longer makes is not lost. The
 * verdict is violation for a new finding or a later control that failed,
 * incomplete when the reasons say why the comparison cannot vouch for what it
 * did not find (among them a masked finding that broke a check its earlier
 * findings did not, an unsearched finding and a lost call; one placement that
 * changed nothing is no reason by itself), and passed otherwise.
 */
export function compareSearches(before: Exploration, after: Exploration): SearchComparison {
  const design = (e: Exploration): string =>
    pythonJson(orderedDefinition(e.design.withHypothesis("redacted").definition()), "compact");
  if (design(before) !== design(after)) {
    throw new ValidationError("Compare searches of the same executable experiment definition");
  }
  const firsts = (e: Exploration): Map<string, Candidate> => {
    const seen = new Map<string, Candidate>();
    for (const c of e.candidates) {
      const key = faultSet(c.faults);
      if (!seen.has(key)) seen.set(key, c);
    }
    return seen;
  };
  const change = (n: number, c: Candidate, earlier: string, later: string): SearchChange => ({
    finding: n,
    faults: c.faults.map(exact),
    issues: [...c.issues],
    before: earlier,
    after: later,
  });
  const known = firsts(before);
  const now = firsts(after);
  const found = before.candidates
    .filter((c) => c.verdict === "violation")
    .map((c, i) => ({ number: i + 1, set: faultKeys(c.faults), candidate: c }));
  const stalledBefore = before.candidates.filter((c) => c.verdict === "incomplete").map((c) => faultKeys(c.faults));
  const registered = new Set(before.registered?.kinds.keys() ?? []);
  const unregistered = new Set([...(after.registered?.kinds.keys() ?? [])].filter((k) => !registered.has(k)));
  const numbers = new Map<string, number>();
  before.candidates.forEach((c, n) => {
    if (!numbers.has(faultSet(c.faults))) numbers.set(faultSet(c.faults), n + 1);
  });
  const listed = before.boundary?.calls ?? [];
  // The set with the fail each failure that lasts in it contains, where the
  // earlier search listed the call it starts from.
  const covered = (c: Candidate): Set<string> => {
    const held = faultKeys(c.faults);
    c.faults.forEach((f, i) => {
      if (f.kind === "outage" || f.invocation !== null) return;
      const from = i === 0 ? 0 : numbers.get(faultSet(c.faults.slice(0, i)));
      for (const s of listed) {
        if (s.after === from && s.operation === f.operation && s.agent === f.agent && s.ordinal === f.start) {
          for (const key of faultKeys([new Fault(f.operation, f.kind, f.agent, null, s.invocation)])) held.add(key);
        }
      }
    });
    return held;
  };
  const uncovered = (set: ReadonlySet<string>, c: Candidate): boolean =>
    c.faults.length > before.depth ||
    !before.complete ||
    c.faults.some((f) => unregistered.has(f.kind)) ||
    stalledBefore.some((part) => subset(part, set));

  const fresh: SearchChange[] = [];
  const persisting: SearchChange[] = [];
  const moved: SearchChange[] = [];
  const masked: SearchChange[] = [];
  const unsearched: SearchChange[] = [];
  const fixed: SearchChange[] = [];
  const unresolved: SearchChange[] = [];
  const exactFindings = new Set<string>();
  const laterViolations: { readonly candidate: Candidate; readonly number: number; readonly index: number }[] = [];
  let hidden = 0;
  let findingNumber = 0;
  after.candidates.forEach((c, index) => {
    if (c.verdict !== "violation") return;
    findingNumber += 1;
    const key = faultSet(c.faults);
    const first = known.get(key);
    const status = first === undefined ? "not run" : first.verdict;
    if (first !== undefined && status === "violation") {
      exactFindings.add(key);
      (subset(broken(c), broken(first)) ? persisting : fresh).push(change(findingNumber, c, status, "violation"));
    } else {
      laterViolations.push({ candidate: c, number: findingNumber, index });
    }
  });

  const laterBySignature = new Map<
    string,
    { readonly candidate: Candidate; readonly number: number; readonly index: number }[]
  >();
  for (const later of laterViolations) {
    const signature = faultMultiset(later.candidate);
    laterBySignature.set(signature, [...(laterBySignature.get(signature) ?? []), later]);
  }
  for (const candidates of laterBySignature.values()) {
    candidates.sort(
      (a, b) => compareInvocationTuples(a.candidate, b.candidate) || a.number - b.number,
    );
  }

  let alignment: CallAlignment | null | undefined;
  const claimedLater = new Set<number>();
  const movedEarlier = new Set<string>();
  for (const earlier of found) {
    const earlierKey = faultSet(earlier.candidate.faults);
    if (exactFindings.has(earlierKey)) continue;
    const candidates = laterBySignature.get(faultMultiset(earlier.candidate)) ?? [];
    let selected: (typeof laterViolations)[number] | undefined;
    for (const later of candidates) {
      if (
        claimedLater.has(later.index) ||
        !subset(broken(later.candidate), broken(earlier.candidate)) ||
        faultSet(later.candidate.faults) === earlierKey
      ) {
        continue;
      }
      if (alignment === undefined) alignment = callAlignment(before, after);
      if (alignment !== null && movedAlignment(earlier.candidate, later.candidate, alignment)) {
        selected = later;
        break;
      }
    }
    const later = selected;
    if (later !== undefined) {
      moved.push({
        ...change(later.number, later.candidate, "violation", "violation"),
        earlier: {
          finding: earlier.number,
          faults: earlier.candidate.faults.map(exact),
        },
      });
      claimedLater.add(later.index);
      movedEarlier.add(earlierKey);
    }
  }

  for (const later of laterViolations) {
    if (claimedLater.has(later.index)) continue;
    const c = later.candidate;
    const set = faultKeys(c.faults);
    const first = known.get(faultSet(c.faults));
    const status = first === undefined ? "not run" : first.verdict;
    const held = covered(c);
    const by = first === undefined ? found.filter((f) => subset(f.set, held)).map((f) => f.number) : [];
    if (by.length > 0) {
      const hiddenBy = new Set(found.filter((f) => by.includes(f.number)).flatMap((f) => [...broken(f.candidate)]));
      if (!subset(broken(c), hiddenBy)) hidden += 1;
      masked.push({ ...change(later.number, c, status, "violation"), by });
    } else if ((status === "not run" || status === "incomplete") && uncovered(set, c)) {
      unsearched.push(change(later.number, c, status, "violation"));
    } else {
      fresh.push(change(later.number, c, status, "violation"));
    }
  }
  for (const { number, candidate } of found) {
    const key = faultSet(candidate.faults);
    if (exactFindings.has(key) || movedEarlier.has(key)) continue;
    const status = now.get(key)?.verdict ?? "not run";
    if (status === "passed") fixed.push(change(number, candidate, "violation", status));
    else if (status !== "violation") unresolved.push(change(number, candidate, "violation", status));
  }
  for (const category of [fresh, persisting, masked, unsearched]) {
    category.sort((a, b) => a.finding - b.finding);
  }

  const prefixes = (e: Exploration): string[] => ["", ...e.candidates.map((c) => faultSet(c.faults))];
  const earlierPrefix = prefixes(before);
  const laterPrefix = prefixes(after);
  const site = (prefix: string, operation: string, agent: string, invocation: number): string =>
    JSON.stringify([prefix, operation, agent, invocation]);
  const varied = new Map<string, number>();
  for (const v of after.varied) {
    varied.set(site(laterPrefix[v.after] ?? "", v.operation, v.agent, v.invocation), v.trials);
  }
  const lost: LostCall[] = [];
  for (const s of before.boundary?.calls ?? []) {
    const trials = varied.get(site(earlierPrefix[s.after] ?? "", s.operation, s.agent, s.invocation));
    if (trials === undefined) continue;
    const prefix = s.after === 0 ? [] : (before.candidates[s.after - 1] as Candidate).faults;
    lost.push({
      faults: prefix.map(exact),
      operation: s.operation,
      agent: s.agent,
      invocation: s.invocation,
      trials,
    });
  }

  const reasons: string[] = [];
  if (after.control !== "passed") {
    reasons.push(`the later control is ${after.control}: the control must pass to explore`);
  } else {
    if (after.candidates.length === 0) reasons.push("the later search ran no candidate");
    else if (after.candidates.every((c) => c.verdict === "ineffective")) {
      reasons.push("every later candidate changed nothing");
    }
    if (after.halt === "work") reasons.push("the proposal budget ended the later search");
    else if (!after.complete) reasons.push("the budget or a stop ended the later search");
    const stalled = after.candidates.filter((c) => c.verdict === "incomplete").length;
    if (stalled > 0) {
      reasons.push(`${stalled} later candidate${stalled !== 1 ? "s" : ""} did not finish with evidence`);
    }
  }
  if (hidden > 0) {
    reasons.push(
      `${plural(hidden, "later finding breaks", "later findings break")} another check than the findings that hid ` +
        (hidden === 1 ? "it" : "them"),
    );
  }
  if (unsearched.length > 0) {
    reasons.push(
      `the earlier search could not cover ${plural(unsearched.length, "later finding", "later findings")}: ` +
        "explore the baseline again with the same depth, budget and kinds",
    );
  }
  if (lost.length > 0) {
    reasons.push(
      `${plural(lost.length, "call", "calls")} that the earlier search covered now ${lost.length === 1 ? "varies" : "vary"}`,
    );
  }
  const verdict: Verdict =
    fresh.length > 0 || after.control === "violation" ? "violation" : reasons.length > 0 ? "incomplete" : "passed";
  return {
    name: after.design.name,
    target: after.design.target,
    before: side(before),
    after: side(after),
    verdict,
    new: fresh,
    persisting,
    moved,
    masked,
    unsearched,
    fixed,
    unresolved,
    lost,
    reasons,
    registered: registeredChange(stated(before.registered), stated(after.registered)),
    manifest: [...new Set([...Object.keys(before.manifest), ...Object.keys(after.manifest)])]
      .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))
      // The perturb.* entries describe the SDK, not the system under test.
      .filter((key) => !key.startsWith("perturb.") && entry(before.manifest, key) !== entry(after.manifest, key))
      .map((key) => ({ entry: key, before: entry(before.manifest, key), after: entry(after.manifest, key) })),
  };
}

// A manifest's own entry: constructor is a label, not Object's.
function entry(manifest: Readonly<Record<string, string>>, key: string): string | null {
  return Object.hasOwn(manifest, key) ? (manifest[key] as string) : null;
}

function stated(registered: Registered | null): Registered {
  return registered ?? new Registered(new Map(), new Map());
}

/**
 * A candidate's fault as the command lines print it: an outage of a domain or
 * a failure that lasts from a call (#76), or an effect at one.
 */
export function named(f: JsonObject): string {
  const limit = (f["limit"] ?? 256) !== 256 ? `, at most ${String(f["limit"])} calls` : "";
  if (f["kind"] === "outage") {
    return (
      `outage of ${String(f["domain"])} from call ${String(f["start"])}` +
      ("ms" in f ? ` for ${String(f["ms"])} ms` : "") +
      ("until" in f ? ` until ${String(f["until"])}` : "") +
      limit
    );
  }
  if (!("invocation" in f)) {
    return `${String(f["kind"])} on ${String(f["operation"])} from call ${String(f["start"])} by ${String(f["agent"])}${limit}`;
  }
  return (
    String(f["kind"]) +
    ("ms" in f ? ` ${String(f["ms"])} ms` : "value" in f ? ` ${String(f["value"])}` : "") +
    ("calls" in f ? ` after ${String(f["calls"])} calls` : "") +
    ` on ${String(f["operation"])} #${String(f["invocation"])} by ${String(f["agent"])}`
  );
}

/** Exact faults as the command lines print them. */
function trigger(faults: readonly JsonObject[]): string {
  return faults.map(named).join(" then ");
}

function by(c: SearchChange): string {
  return (c.by ?? []).map((n) => `finding-${String(n)}`).join(", ");
}

/** A lost call as the command lines name it. */
function place(call: LostCall): string {
  const after = call.faults.length > 0 ? ` after ${trigger(call.faults)}` : "";
  return `${call.operation} #${String(call.invocation)} by ${call.agent}${after}`;
}

/**
 * Each finding and lost call of a search comparison: its class and the line
 * the command lines print for it, in their order.
 */
function searchEntries(change: SearchComparison): [string, string][] {
  const entries: [string, string][] = [];
  for (const c of change.new) {
    entries.push(["new", `new finding-${c.finding}: ${trigger(c.faults)} (before: ${c.before}): ${c.issues.join(" ")}`]);
  }
  for (const c of change.persisting) {
    entries.push(["persisting", `persisting finding-${c.finding}: ${trigger(c.faults)}: ${c.issues.join(" ")}`]);
  }
  for (const c of change.moved) {
    const earlier = c.earlier as { finding: number; faults: readonly JsonObject[] };
    entries.push([
      "moved",
      `moved finding-${c.finding}: ${trigger(c.faults)} ` +
        `(from finding-${earlier.finding}: ${trigger(earlier.faults)}): ${c.issues.join(" ")}`,
    ]);
  }
  for (const c of change.masked) {
    entries.push([
      "masked",
      `masked finding-${c.finding}: ${trigger(c.faults)} (by ${by(c)} before): ${c.issues.join(" ")}`,
    ]);
  }
  for (const c of change.unsearched) {
    entries.push([
      "unsearched",
      `unsearched finding-${c.finding}: ${trigger(c.faults)} (before: ${c.before}): ${c.issues.join(" ")}`,
    ]);
  }
  for (const c of change.fixed) entries.push(["fixed", `fixed: ${trigger(c.faults)} (finding-${c.finding} before)`]);
  for (const c of change.unresolved) entries.push(["unresolved", `unresolved: ${trigger(c.faults)} (after: ${c.after})`]);
  for (const call of change.lost) {
    entries.push(["lost", `lost: ${place(call)} (made in only ${plural(call.trials, "later trial", "later trials")})`]);
  }
  return entries;
}

/** A search comparison in a few lines, as the command lines print it. */
export function searchLines(change: SearchComparison): string[] {
  const lines = [
    `${change.name} ${change.before.variant} to ${change.after.variant}: ${change.verdict}; ` +
      `${change.new.length} new, ${change.persisting.length} persisting, ` +
      `${change.moved.length} moved, ${change.masked.length} masked, ${change.unsearched.length} unsearched, ` +
      `${change.fixed.length} fixed, ${change.unresolved.length} unresolved, ${change.lost.length} lost`,
  ];
  for (const [, text] of searchEntries(change)) lines.push(`  ${text}`);
  for (const reason of change.reasons) lines.push(`  ${reason}`);
  lines.push(...registeredLines(change.registered));
  for (const m of change.manifest) {
    lines.push(`  manifest ${m.entry}: ${m.before || "(none)"} to ${m.after || "(none)"}`);
  }
  return lines;
}

/**
 * One testcase for the later search, one per finding and one per lost call: a
 * new finding fails, a persisting, masked or unresolved one is skipped, an
 * unsearched finding and a lost call are errors, a moved finding is skipped,
 * and a fixed finding passes.
 */
function searchJunit(change: SearchComparison): string {
  const cases: [string, [string, string, string] | null][] = [];
  const reasons = change.reasons.join("; ");
  if (change.after.control === "violation") cases.push(["search", ["failure", "violation", reasons]]);
  else if (reasons) cases.push(["search", ["error", "incomplete", reasons]]);
  else cases.push(["search", null]);
  for (const c of change.new) {
    cases.push([trigger(c.faults), ["failure", "new", `before: ${c.before}; ${c.issues.join(" ")}`]]);
  }
  for (const c of change.persisting) cases.push([trigger(c.faults), ["skipped", "persisting", c.issues.join(" ")]]);
  for (const c of change.moved) {
    const earlier = c.earlier as { finding: number; faults: readonly JsonObject[] };
    cases.push([
      trigger(c.faults),
      [
        "skipped",
        "moved",
        `from finding-${earlier.finding}: ${trigger(earlier.faults)}; ${c.issues.join(" ")}`,
      ],
    ]);
  }
  for (const c of change.masked) {
    cases.push([trigger(c.faults), ["skipped", "masked", `by ${by(c)}; ${c.issues.join(" ")}`]]);
  }
  for (const c of change.unsearched) {
    cases.push([trigger(c.faults), ["error", "unsearched", `before: ${c.before}; ${c.issues.join(" ")}`]]);
  }
  for (const c of change.fixed) cases.push([trigger(c.faults), null]);
  for (const c of change.unresolved) cases.push([trigger(c.faults), ["skipped", "unresolved", `after: ${c.after}`]]);
  for (const call of change.lost) {
    cases.push([place(call), ["error", "lost", `made in only ${plural(call.trials, "later trial", "later trials")}`]]);
  }
  return suite(change.name, change.target, cases);
}

/**
 * Why one search cannot vouch for what it did not find: the reasons
 * compareSearches states for a later search, and the size of explore.json
 * where the command lines name it.
 */
function explorationReasons(e: Exploration): string[] {
  if (e.control !== "passed") return [`the control is ${e.control}: the control must pass to explore`];
  const reasons: string[] = [];
  if (e.candidates.length === 0) reasons.push("the search ran no candidate");
  else if (e.candidates.every((c) => c.verdict === "ineffective")) reasons.push("every candidate changed nothing");
  if (!e.complete) {
    const sized = (e.boundary?.size ?? 0) > 0;
    if (e.halt === "work") reasons.push("the proposal budget ended the search");
    else if (e.stoppedAt !== null) reasons.push("a stop interrupted the proposal count");
    else reasons.push(sized ? "the size of explore.json ended the search" : "the budget or a stop ended the search");
  }
  const stalled = e.candidates.filter((c) => c.verdict === "incomplete").length;
  if (stalled > 0) reasons.push(`${stalled} candidate${stalled !== 1 ? "s" : ""} did not finish with evidence`);
  return reasons;
}

/**
 * An exploration's junit.xml (#72): one testcase for the search and one
 * failing testcase per finding. The search fails when the control violated a
 * check and is an error when it cannot vouch for what it did not find, so the
 * report fails exactly when the command lines exit 1 and holds an error
 * whenever they exit 3.
 */
function explorationJunit(e: Exploration): string {
  const reasons = explorationReasons(e);
  const text = reasons.join("; ");
  const cases: [string, [string, string, string] | null][] = [
    [
      "search",
      e.control === "violation"
        ? ["failure", "violation", text]
        : reasons.length > 0
          ? ["error", "incomplete", text]
          : null,
    ],
  ];
  e.candidates
    .filter((c) => c.verdict === "violation")
    .forEach((c, i) => {
      cases.push([trigger(c.faults.map(exact)), ["failure", `finding-${i + 1}.json`, c.issues.join(" ")]]);
    });
  return suite(e.design.name, e.design.target, cases);
}

/** The schema every SARIF file Perturb writes names. */
export const SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json";

/**
 * The rules of every SARIF file Perturb writes, in this order, as id, default
 * level, short and full description (ADR 0082). The three runtimes hold the
 * same table, so the files are byte for byte the same.
 */
const SARIF_RULES: readonly (readonly [string, string, string, string])[] = [
  [
    "violation",
    "error",
    "A check was violated",
    "An arm of the run, or the control of the search, violated a check of the definition: the agent broke an " +
      "obligation under the faults the definition injects.",
  ],
  [
    "finding",
    "error",
    "A set of faults makes the agent violate a check",
    "The search found a set of faults under which the agent violates a check while the control passes. " +
      "finding-N.json beside this file is a definition that reproduces it with perturb run.",
  ],
  [
    "new",
    "error",
    "A finding the earlier search did not have",
    "compare-search found a finding whose fault set the earlier search ran without breaking the same checks: the " +
      "change introduced it.",
  ],
  [
    "incomplete",
    "warning",
    "The evidence cannot decide",
    "An arm or a search ended without the evidence to pass or fail: a check left open, a fault that never fired " +
      "or never applied, a stop, a deadline, an error in the host, or a search that cannot vouch for what it did " +
      "not find.",
  ],
  [
    "unsearched",
    "warning",
    "A finding the earlier search could not cover",
    "compare-search found a finding whose fault set the earlier search could not cover: it has more faults than " +
      "its depth or a kind it did not register, or the budget, a stop or an incomplete candidate ended it there.",
  ],
  [
    "lost",
    "warning",
    "A call the later search explored no more",
    "compare-search found a call the earlier search placed faults on that the later search made in only some of " +
      "its arms after the same faults, so it explored it no more.",
  ],
  [
    "unresolved",
    "warning",
    "An earlier finding the later search did not confirm fixed",
    "compare-search found an earlier finding whose fault set the later search left incomplete, changed nothing " +
      "with or did not run: the fix is not confirmed.",
  ],
  [
    "persisting",
    "note",
    "A finding the earlier search had too",
    "compare-search found a finding whose fault set broke the same checks in the earlier search: it is known and " +
      "does not fail the comparison.",
  ],
  [
    "masked",
    "note",
    "A finding the earlier search skipped as a superset of its findings",
    "compare-search found a finding whose fault set the earlier search skipped because it contains earlier " +
      "findings: it is known and does not fail the comparison.",
  ],
  [
    "assurance",
    "warning",
    "The treatments cannot bound the failure rate",
    "A run that declares independent sampling states whether its treatments rule out the failure rate the " +
      "definition tolerates. A warning means too few treatments or no tolerance; a note means the arms already " +
      "show the failure or the missing treatments.",
  ],
  [
    "moved",
    "note",
    "A finding shifted from an earlier invocation",
    "compare-search matched a finding to an earlier finding at shifted invocations: it is known and does not " +
      "fail the comparison.",
  ],
];

const SARIF_HELP = "https://github.com/yoichiozaki/perturb/blob/main/docs/guide/ci.md#sarif";

/** A SARIF result before it is located: rule, level and message. */
type SarifEntry = readonly [string, string, string];

/**
 * The SARIF artifact URI of a path as a command line was given it (ADR
 * 0082): its segments split at / and \, without empty and . segments, joined
 * by / after a / when the path began with a separator, with every UTF-8 byte
 * outside A-Z a-z 0-9 - . _ ~ / percent-encoded. A path relative to the
 * repository's root is what code scanning matches against its files.
 */
export function artifactUri(path: string): string {
  const segments = path.split(/[/\\]/).filter((s) => s !== "" && s !== ".");
  const joined = (path.startsWith("/") || path.startsWith("\\") ? "/" : "") + segments.join("/");
  let uri = "";
  for (const byte of Buffer.from(joined, "utf8")) {
    const ch = String.fromCharCode(byte);
    uri += /[A-Za-z0-9\-._~/]/.test(ch) ? ch : `%${byte.toString(16).toUpperCase().padStart(2, "0")}`;
  }
  return uri;
}

/** A SARIF 2.1.0 log with one result per entry, each located at the first line of path. */
function sarif(entries: readonly SarifEntry[], path: string): string {
  const location = {
    physicalLocation: { artifactLocation: { uri: artifactUri(path) }, region: { startLine: 1 } },
  };
  const index = new Map(SARIF_RULES.map(([rule], n) => [rule, n]));
  const document = {
    $schema: SARIF_SCHEMA,
    version: "2.1.0",
    runs: [
      {
        tool: {
          driver: {
            name: "Perturb",
            informationUri: "https://github.com/yoichiozaki/perturb",
            rules: SARIF_RULES.map(([rule, level, short, full]) => ({
              id: rule,
              shortDescription: { text: short },
              fullDescription: { text: full },
              help: { text: `${full} See ${SARIF_HELP}.` },
              defaultConfiguration: { level },
            })),
          },
        },
        results: entries.map(([rule, level, text]) => ({
          ruleId: rule,
          ruleIndex: index.get(rule) as number,
          level,
          message: { text },
          locations: [location],
        })),
      },
    ],
  };
  return pythonJson(document, "indented");
}

/**
 * A run's SARIF results: an error for each Failed arm, a warning for each
 * other arm that did not pass, and the assurance as a warning where it is a
 * gate the arms cannot show and as a note where they already show it, as
 * junit.xml has them.
 */
function runSarif(after: Run): SarifEntry[] {
  const entries: SarifEntry[] = after.results
    .filter((row) => row.outcome !== "Passed")
    .map((row) => [
      row.outcome === "Failed" ? "violation" : "incomplete",
      row.outcome === "Failed" ? "error" : "warning",
      `${after.name}: ${explain(row, after.design)}`,
    ]);
  const value = after.assurance;
  if (value !== null && value.verdict !== "passed") {
    const gate = value.reason === "no_tolerance" || value.reason === "too_few";
    entries.push(["assurance", gate ? "warning" : "note", `${after.name}: ${assuranceText(value)}`]);
  }
  return entries;
}

/**
 * An exploration's SARIF results: the search as an error when its control
 * violated a check and as a warning when it cannot vouch for what it did not
 * find, and an error for each finding, as junit.xml has them.
 */
function explorationSarif(e: Exploration): SarifEntry[] {
  const name = e.design.name;
  const reasons = explorationReasons(e).join("; ");
  const entries: SarifEntry[] = [];
  if (e.control === "violation") entries.push(["violation", "error", `${name}: ${reasons}`]);
  else if (reasons) entries.push(["incomplete", "warning", `${name}: ${reasons}`]);
  e.candidates
    .filter((c) => c.verdict === "violation")
    .forEach((c, i) => {
      const faults = trigger(c.faults.map(exact));
      entries.push(["finding", "error", `${name}: finding-${i + 1}.json: ${faults}: ${c.issues.join(" ")}`]);
    });
  return entries;
}

/**
 * A search comparison's SARIF results: the later search as junit.xml has it,
 * then each finding and lost call but the fixed ones at its rule's level,
 * with the line the command lines print for it.
 */
function searchSarif(change: SearchComparison): SarifEntry[] {
  const name = change.name;
  const reasons = change.reasons.join("; ");
  const entries: SarifEntry[] = [];
  if (change.after.control === "violation") entries.push(["violation", "error", `${name}: ${reasons}`]);
  else if (reasons) entries.push(["incomplete", "warning", `${name}: ${reasons}`]);
  const levels = new Map(SARIF_RULES.map(([rule, level]) => [rule, level]));
  for (const [kind, text] of searchEntries(change)) {
    if (kind !== "fixed") entries.push([kind, levels.get(kind) as string, `${name}: ${text}`]);
  }
  return entries;
}

/** A JUnit suite of named testcases, each passed or with its tag, message and text. */
function suite(name: string, target: string, cases: readonly [string, [string, string, string] | null][]): string {
  const tags = cases.flatMap(([, outcome]) => (outcome === null ? [] : [outcome[0]]));
  const count = (tag: string): string => String(tags.filter((t) => t === tag).length);
  let body = "";
  for (const [caseName, outcome] of cases) {
    const inner = outcome === null ? "" : element(outcome[0], [["message", outcome[1]]], outcome[2]);
    body += element(
      "testcase",
      [
        ["classname", target],
        ["name", caseName],
      ],
      "",
      inner,
    );
  }
  return (
    "<?xml version='1.0' encoding='utf-8'?>\n" +
    element(
      "testsuite",
      [
        ["name", name],
        ["tests", String(cases.length)],
        ["failures", count("failure")],
        ["errors", count("error")],
        ["skipped", count("skipped")],
      ],
      "",
      body,
    )
  );
}

/**
 * Write changes.json, the compareSearches document, changes.xml, a JUnit
 * report in which a new finding fails, and changes.html, a standalone page
 * that states what the command lines print, and with options.sarif,
 * changes.sarif with each result located at that path. A folder that holds a
 * run record, a pool or an exploration is refused rather than mixed.
 */
export function reportSearchComparison(
  before: Exploration,
  after: Exploration,
  directory: string,
  options: SarifOptions = {},
): SearchComparison {
  const change = compareSearches(before, after);
  claim(directory, "comparison");
  const page = template("changes.html");
  mkdirSync(directory, { recursive: true });
  const version = after.design.apiVersion;
  const compact = evidenceJson(version, change, "compact");
  const outputs = new Map([
    ["changes.json", evidenceJson(version, change, "indented")],
    ["changes.xml", searchJunit(change)],
    ["changes.html", page.replace(PLACEHOLDER, () => compact.replaceAll("<", "\\u003c"))],
  ]);
  if (options.sarif !== undefined) outputs.set("changes.sarif", sarif(searchSarif(change), options.sarif));
  publish(directory, outputs);
  return change;
}
