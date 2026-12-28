/**
 * What a run record says to a reader: its statistics, an explanation of each
 * arm that did not pass, and the report files that the other runtimes'
 * command lines write (python/perturb/reporting.py). Every number and line is
 * written as Python writes it, so the three command lines print the same text.
 */

import { randomBytes } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { EOL } from "node:os";
import { join } from "node:path";

import { assuranceText, evaluable, type Run, type Trial, type Verdict } from "./engine.js";
import { orderedDefinition, type Exploration } from "./exploration.js";
import { ValidationError, type Check, type Experiment, type Fault } from "./model.js";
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

/** A number that Python holds as a float, so it is written with a fraction. */
class Float {
  constructor(readonly value: number) {}
}

/** The shortest digits that read back as x, in Python's repr layout. */
export function pythonFloat(x: number): string {
  if (!Number.isFinite(x)) throw new ValidationError("A report holds finite numbers only");
  if (Object.is(x, -0)) return "-0.0";
  const [mantissa, power] = x.toExponential().split("e") as [string, string];
  const sign = mantissa.startsWith("-") ? "-" : "";
  const digits = mantissa.replace("-", "").replace(".", "");
  const exponent = Number(power);
  if (exponent < -4 || exponent >= 16) {
    const fraction = digits.length > 1 ? `.${digits.slice(1)}` : "";
    const scale = `${exponent < 0 ? "-" : "+"}${String(Math.abs(exponent)).padStart(2, "0")}`;
    return `${sign}${digits[0]}${fraction}e${scale}`;
  }
  if (exponent < 0) return `${sign}0.${"0".repeat(-exponent - 1)}${digits}`;
  const whole = digits.slice(0, exponent + 1).padEnd(exponent + 1, "0");
  return `${sign}${whole}.${digits.slice(exponent + 1) || "0"}`;
}

/** A JSON string as Python's json.dumps writes it, with only ASCII characters. */
function pythonString(value: string): string {
  let out = '"';
  for (const ch of value) {
    const code = ch.codePointAt(0) as number;
    if (ch === '"') out += '\\"';
    else if (ch === "\\") out += "\\\\";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (ch === "\b") out += "\\b";
    else if (ch === "\f") out += "\\f";
    else if (code >= 0x20 && code <= 0x7e) out += ch;
    else {
      for (let i = 0; i < ch.length; i += 1) {
        out += `\\u${ch.charCodeAt(i).toString(16).padStart(4, "0")}`;
      }
    }
  }
  return `${out}"`;
}

type Layout = "compact" | "spaced" | "indented";

/**
 * value as Python's json.dumps writes it: compact with separators (",", ":"),
 * spaced by default, or indented by two spaces.
 */
export function pythonJson(value: unknown, layout: Layout = "spaced", depth = 0): string {
  if (value === null || value === undefined) return "null";
  if (value === true) return "true";
  if (value === false) return "false";
  if (value instanceof Float) return pythonFloat(value.value);
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new ValidationError("Expected an integer");
    return String(value);
  }
  if (typeof value === "string") return pythonString(value);
  const [comma, colon] = layout === "compact" ? [",", ":"] : layout === "spaced" ? [", ", ": "] : [",", ": "];
  const entries = Array.isArray(value)
    ? value.map((item): [string | null, unknown] => [null, item])
    : value instanceof Map
      ? [...value].map(([k, v]): [string | null, unknown] => [String(k), v])
      : Object.entries(value as object).map(([k, v]): [string | null, unknown] => [k, v]);
  const [open, close] = Array.isArray(value) ? ["[", "]"] : ["{", "}"];
  if (entries.length === 0) return `${open}${close}`;
  const parts = entries.map(
    ([key, item]) =>
      (key === null ? "" : `${pythonString(key)}${colon}`) + pythonJson(item, layout, depth + 1),
  );
  if (layout !== "indented") return `${open}${parts.join(comma)}${close}`;
  const inner = "  ".repeat(depth + 1);
  return `${open}\n${inner}${parts.join(`${comma}\n${inner}`)}\n${"  ".repeat(depth)}${close}`;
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
  ]);
  return JSON.stringify([events, metrics, row.issues]);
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
  const rows = run.results.filter((r) => r.arm === "treatment");
  const complete = rows.filter(evaluable);
  const planned = run.design.trials;
  const n = complete.length;
  const failures = complete.filter((r) => r.outcome === "Failed").length;
  const distinct = new Set(complete.map(signature)).size;
  const sampling = run.design.sampling;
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

/** The statistics as Python's json.dumps writes them. */
export function statisticsJson(stats: Statistics, layout: Layout = "spaced"): string {
  return pythonJson(
    {
      ...stats,
      failure_rate: stats.failure_rate === null ? null : new Float(stats.failure_rate),
      wilson95: stats.wilson95 === null ? null : stats.wilson95.map((x) => new Float(x)),
    },
    layout,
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
      parts.push(`${issue} (${f.kind} on ${f.operation} never applied: ${counts})`);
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
    for (const derived of ["comparison.json", "pool.json"]) {
      if (!outputs.has(derived)) rmSync(join(directory, derived), { force: true });
    }
    for (const [temporary, final] of staged) renameSync(temporary, final);
    for (const stale of remove) rmSync(stale, { force: true });
  } catch (error) {
    for (const [temporary] of staged) rmSync(temporary, { force: true });
    throw error;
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
 * Write report.html, junit.xml, stats.json and run.json for a run. Each file
 * is replaced whole; a stale comparison or pool is removed. A folder that
 * holds an exploration is refused rather than mixed.
 */
export function report(after: Run, directory: string): void {
  if (existsSync(join(directory, "explore.json"))) {
    throw new ValidationError(
      `${directory} holds explore.json; write the report to another folder`,
    );
  }
  mkdirSync(directory, { recursive: true });
  const page = template("report.html");
  const document = after.document();
  const embedded = pythonJson(
    { before: null, after: document, comparison: null },
    "compact",
  ).replaceAll("<", "\\u003c");
  const outputs = new Map([
    ["report.html", page.replace(PLACEHOLDER, () => embedded)],
    ["junit.xml", junit(after)],
    ["stats.json", statisticsJson(statistics(after), "indented")],
    // The record goes last: it is the evidence the other files are derived from.
    ["run.json", pythonJson(document, "compact")],
  ]);
  publish(directory, outputs);
}

/**
 * Write explore.json, a standalone explore.html and finding-N.json, one
 * minimal definition that reproduces each finding. Each file is replaced whole
 * and finding files of an earlier exploration are removed. A folder that holds
 * a run record or a pool is refused rather than mixed.
 */
export function reportExploration(exploration: Exploration, directory: string): void {
  for (const evidence of ["run.json", "pool.json"]) {
    if (existsSync(join(directory, evidence))) {
      throw new ValidationError(`${directory} holds ${evidence}; write the exploration to another folder`);
    }
  }
  const page = template("explore.html");
  mkdirSync(directory, { recursive: true });
  const document = exploration.document();
  const outputs = new Map(
    exploration.findings.map((plan, n) => [
      `finding-${n + 1}.json`,
      pythonJson(orderedDefinition(plan.definition()), "indented"),
    ]),
  );
  const embedded = pythonJson(document, "compact").replaceAll("<", "\\u003c");
  outputs.set("explore.html", page.replace(PLACEHOLDER, () => embedded));
  outputs.set("explore.json", pythonJson(document, "indented"));
  const stale = readdirSync(directory)
    .filter((name) => /^finding-[0-9]+\.json$/.test(name) && !outputs.has(name))
    .map((name) => join(directory, name));
  publish(directory, outputs, stale);
}
