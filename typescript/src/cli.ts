#!/usr/bin/env node
/**
 * The perturb command line of the TypeScript SDK: semantic, init, validate,
 * run, replay, report, compare, pool, explore, verify-search, compare-search
 * and campaign commands, distill and migrate, with the output and exit codes of the Python and .NET
 * command lines (0 passed, 1 a check was violated, 2 invalid input, 3 evidence
 * incomplete).
 */

import { closeSync, existsSync, mkdirSync, openSync, readFileSync, readSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { EOL } from "node:os";
import { basename, dirname, join, parse as parsePath, resolve, sep } from "node:path";

import { assurance, assuranceText, phaseOf, required, requireRunnable, run, type Intervention, type Run } from "./engine.js";
import {
  SEMANTIC_LIMIT,
  SemanticPlan,
  SemanticRun,
  SemanticSearch,
  exploreSemantic,
  runSemantic,
} from "./envelope.js";
import {
  exact,
  exploreVerified,
  validateExplorationResume,
  type Candidate,
  type ExploreRunOptions,
  type Exploration,
} from "./exploration.js";
import { migrate } from "./migration.js";
import {
  Experiment,
  LEGACY,
  ValidationError,
  boundedRead,
  checkManifest,
  decode,
  integer,
  isObject,
  ordered,
  utf8,
  SDK_VERSION,
  SLOTS,
  type Domain,
  type Fault,
  type Phase,
} from "./model.js";
import { DECIDED } from "./obligations.js";
import { distill, planCampaign, readCampaignResult, readExploration, readRecord, verifyCampaign } from "./reader.js";
import {
  MAX_POOL,
  campaignComparisonJson,
  claim,
  claimCampaign,
  comparison,
  comparisonJson,
  explain,
  exitCode,
  named,
  pool,
  pythonJson,
  report,
  reportCampaign,
  reportCampaignComparison,
  reportExploration,
  reportPool,
  reportSearchComparison,
  reportSemantic,
  searchLines,
  statistics,
  statisticsJson,
} from "./report.js";
import { builtin, kinds } from "./targets.js";

const USAGE = `usage: perturb [-h] [--version] {semantic,init,validate,run,replay,report,compare,compare-campaign,pool,explore,verify-search,compare-search,plan-campaign,verify-campaign,distill,migrate} ...

Run Perturb experiments on the built-in simulations and read records. Options
go before or after the paths, as --name value or --name=value; -h or --help
after any command prints this text, and --version prints the version.

  semantic {run,explore,verify,verify-search} PATH
                         run or verify bounded v2 evidence
      run, explore: [--variant {broken,fixed}] [--out DIR] [--stop-file PATH]
      explore: [--budget N]
  init                   write experiments/refund.json to start from
  validate PATH          check definitions in a file or directory
  run PATH               run a definition against a built-in simulation
      [--variant {fixed,broken}] [--dry-run] [--stop-file PATH]
      [--manifest KEY=VALUE] [--seed N] [--out DIR] [--sarif]
  replay PATH            verify a record and print its trace without re-running
  report PATH [--out DIR] [--sarif]
                         write HTML, JUnit and statistics for a record
  compare BEFORE PATH [--out DIR] [--sarif]
                         compare two records of the same definition
  compare-campaign BEFORE AFTER [--out DIR]
                         pair predeclared campaign results by task, replicate and trial
  pool RECORD [RECORD ...] [--before RECORD [RECORD ...]] [--out DIR]
      [--bound BP] [--confidence BP]
                         pool records of one definition, optionally against a
                         before pool; with --bound, exit by whether the pool
                         rules out that failure rate (10 to 9999 basis points,
                         at a confidence of 5000 to 9999, default 9500)
  explore PATH           search the faults a definition allows for minimal sets
      [--variant {fixed,broken}] [--depth N] [--budget N] [--parallel N]
      [--resume PATH] [--out DIR]
      [--stop-file PATH] [--manifest KEY=VALUE] that violate it
      [--alone OP]       try faults on OP only by themselves
      [--sarif]
  verify-search PATH     verify a perturb.dev/v3alpha1 explore.json and print
                         the space it searched
  compare-search BEFORE PATH [--out DIR] [--sarif]
                         compare the findings of two explorations of one
                         definition; exit 1 on a new finding
  plan-campaign DEFINITION --task ALIAS [--task ALIAS ...] --replicates N
      --system ID --revision REV --dataset ID --version VER --out PLAN
                         predeclare the tasks, samples and failure rate gate
  verify-campaign PLAN RECORD [RECORD ...] --out DIR
                         verify all planned cells and write campaign.json
  distill PATH --trial N --out FILE [--model OP]
                         write an offline definition from a failed treatment in a run record
  migrate PATH [--check] [--out PATH]
                         write definitions in a file or directory as
                         perturb.dev/v3alpha1 and print each change that can
                         alter a verdict; --check writes nothing and exits 1
                         when one would change

--sarif also writes report.sarif, explore.sarif or changes.sarif beside the
JUnit file: SARIF 2.1.0 for code scanning, with each result located at PATH.

Exit codes: 0 passed, 1 a check was violated, 2 invalid input, 3 evidence incomplete.`;

const COMMANDS = [
  "semantic",
  "init",
  "validate",
  "run",
  "replay",
  "report",
  "compare",
  "compare-campaign",
  "pool",
  "explore",
  "verify-search",
  "compare-search",
  "plan-campaign",
  "verify-campaign",
  "distill",
  "migrate",
];

interface Options {
  /** The positional arguments: none for init, before and path for compare, the records for pool, else path. */
  readonly positional: readonly string[];
  readonly path: string;
  readonly before: readonly string[] | null;
  readonly variant: string;
  readonly dryRun: boolean;
  readonly sarif: boolean;
  /** migrate --check: write nothing and exit 1 when a definition would change. */
  readonly check: boolean;
  readonly stopFile: string | null;
  readonly manifest: readonly string[];
  readonly alone: readonly string[];
  readonly tasks: readonly string[];
  readonly replicates: string | null;
  readonly system: string | null;
  readonly revision: string | null;
  readonly dataset: string | null;
  readonly version: string | null;
  readonly seed: string | null;
  readonly trial: string | null;
  readonly model: string;
  readonly depth: string | null;
  readonly budget: string | null;
  readonly parallel: string | null;
  readonly resume: string | null;
  readonly bound: string | null;
  readonly confidence: string | null;
  readonly out: string | null;
}

class UsageError extends Error {}

/** -h or --help, met where argparse meets it: the command prints its usage and exits 0. */
class Help extends Error {}

/** A negative number, which argparse reads as a value rather than an option (Python 3.11 to 3.13). */
const NEGATIVE = /^-[0-9]+$|^-[0-9]*\.[0-9]+$/;

/** Whether argparse reads arg as a value rather than as an option. */
function value(arg: string | undefined): boolean {
  return (
    arg !== undefined && (!arg.startsWith("-") || arg === "-" || NEGATIVE.test(arg) || arg.includes(" "))
  );
}

/** The integer options, which take an optional minus sign and ASCII digits only. */
const INTEGERS = ["--seed", "--trial", "--depth", "--budget", "--parallel", "--bound", "--confidence", "--replicates"];

/** Space, tab, line feed, vertical tab, form feed and carriage return: what a blank --stop-file holds. */
const BLANK = /^[ \t\n\v\f\r]*$/;

/**
 * Parse a command's arguments as argparse would, refusing a repeated option.
 * Each option's value is checked as argparse converts it, when the option is
 * read, so an invalid value before -h or --help is an error and one after it
 * is not; arguments argparse does not recognize are reported at the end.
 */
function parse(command: string, args: readonly string[]): Options {
  const allowed: Record<string, readonly string[]> = {
    init: [],
    validate: [],
    replay: [],
    distill: ["--trial", "--out", "--model"],
    "verify-search": [],
    report: ["--out", "--sarif"],
    compare: ["--out", "--sarif"],
    "compare-campaign": ["--out"],
    "compare-search": ["--out", "--sarif"],
    "plan-campaign": ["--task", "--replicates", "--system", "--revision", "--dataset", "--version", "--out"],
    "verify-campaign": ["--out"],
    pool: ["--before", "--out", "--bound", "--confidence"],
    run: ["--variant", "--dry-run", "--stop-file", "--manifest", "--seed", "--out", "--sarif"],
    explore: ["--variant", "--depth", "--budget", "--parallel", "--resume", "--out", "--stop-file", "--manifest", "--alone", "--sarif"],
    "semantic run": ["--variant", "--out", "--stop-file"],
    "semantic explore": ["--variant", "--out", "--stop-file", "--budget"],
    "semantic verify": [],
    "semantic verify-search": [],
    migrate: ["--check", "--out"],
  };
  const known = allowed[command] ?? [];
  const values = new Map<string, string>();
  const manifest: string[] = [];
  const alone: string[] = [];
  const tasks: string[] = [];
  let before: string[] | null = null;
  // Options argparse does not know, with the place each had, for the message at the end.
  const unknown: [number, string][] = [];
  // Each run of positional arguments between options, with the place of each.
  const chunks: [number, string][][] = [[]];
  // The run that the first `--` joins, and its place there: every later argument is positional.
  let dashes: { chunk: [number, string][]; at: number } | null = null;
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i] as string;
    if (arg === "--") {
      const chunk = chunks[chunks.length - 1] as [number, string][];
      dashes = { chunk, at: chunk.length };
      chunk.push([i, arg], ...args.slice(i + 1).map((rest, k): [number, string] => [i + 1 + k, rest]));
      break;
    }
    if (arg === "-h" || arg === "--help") throw new Help();
    if (value(arg)) {
      (chunks[chunks.length - 1] as [number, string][]).push([i, arg]);
      continue;
    }
    chunks.push([]);
    const equals = arg.indexOf("=");
    const name = equals < 0 ? arg : arg.slice(0, equals);
    if (!known.includes(name)) {
      unknown.push([i, arg]);
      continue;
    }
    if (name === "--dry-run" || name === "--sarif" || name === "--check") {
      if (equals >= 0) throw new UsageError(`argument ${name}: ignored explicit argument '${arg.slice(equals + 1)}'`);
      if (values.has(name)) throw new UsageError(`option ${name} specified more than once`);
      values.set(name, "");
      continue;
    }
    if (name === "--before") {
      // One or more records, up to the next option.
      if (before !== null) throw new UsageError("option --before specified more than once");
      before = equals >= 0 ? [arg.slice(equals + 1)] : [];
      while (equals < 0 && value(args[i + 1])) {
        before.push(args[i + 1] as string);
        i += 1;
      }
      if (before.length === 0) throw new UsageError("argument --before: expected at least one argument");
      continue;
    }
    let text: string;
    if (equals >= 0) {
      text = arg.slice(equals + 1);
    } else {
      const next = args[i + 1];
      if (!value(next)) throw new UsageError(`argument ${name}: expected one argument`);
      text = next as string;
      i += 1;
    }
    if (INTEGERS.includes(name) && !/^-?[0-9]+$/.test(text)) {
      throw new UsageError(`argument ${name}: invalid integer: '${text}'`);
    }
    if (name === "--variant" && text !== "fixed" && text !== "broken") {
      // Each parser lists its choices in the order it declares them.
      const choices = command.startsWith("semantic ") ? "broken, fixed" : "fixed, broken";
      throw new UsageError(`argument --variant: invalid choice: '${text}' (choose from ${choices})`);
    }
    if (name === "--stop-file" && BLANK.test(text)) {
      throw new UsageError("argument --stop-file: an empty path names no file");
    }
    if (name === "--manifest" || name === "--alone" || name === "--task") {
      (name === "--manifest" ? manifest : name === "--alone" ? alone : tasks).push(text);
      continue;
    }
    if (values.has(name)) throw new UsageError(`option ${name} specified more than once`);
    values.set(name, text);
  }
  const separator = dashes;
  // A run without the first `--`; a later `--` is a value.
  const strip = (chunk: [number, string][]): [number, string][] =>
    separator === null || separator.chunk !== chunk ? chunk : chunk.filter((_, n) => n !== separator.at);
  const groups = chunks.filter((chunk) => chunk.length > 0);
  // What argparse leaves over, in the order of the arguments.
  const left = (extra: [number, string][]): void => {
    const all = [...unknown, ...extra].sort(([a], [b]) => a - b);
    if (all.length > 0) throw new UsageError(`unrecognized arguments: ${all.map(([, arg]) => arg).join(" ")}`);
  };
  const required = (names: string[], count: number): void => {
    const missing = names.slice(count);
    if (command === "distill") missing.push(...["--trial", "--out"].filter((key) => !values.has(key)));
    if (command === "plan-campaign" || command === "verify-campaign") {
      missing.push(...known.filter((name) => name === "--task" ? tasks.length === 0 : !values.has(name)));
    }
    if (missing.length > 0) throw new UsageError(`the following arguments are required: ${missing.join(", ")}`);
  };
  let positional: string[];
  if (command === "pool" || command === "verify-campaign") {
    // The records are the first run of positional arguments, which a `--` and everything
    // after it join; argparse leaves a later run unrecognized, its `--` included.
    const [first, ...extra] = groups;
    const records = first === undefined ? [] : strip(first);
    if (command === "verify-campaign" && records.length === 1 && extra.length > 0) {
      records.push(...strip(extra.shift()!));
    }
    required(command === "pool" ? ["RECORD"] : ["PLAN", "RECORD"], records.length);
    left(extra.flat());
    positional = records.map(([, arg]) => arg);
  } else {
    const names =
      command === "init" ? []       : command === "compare" || command === "compare-search" || command === "compare-campaign" ? ["before", "path"]
        : command === "plan-campaign" ? ["DEFINITION"] : ["path"];
    const all = groups.flatMap(strip);
    required(names, all.length);
    left(all.slice(names.length));
    positional = all.map(([, arg]) => arg);
  }
  return {
    positional,
    path: positional[positional.length - 1] ?? "",
    before,
    variant: values.get("--variant") ?? "fixed",
    dryRun: values.has("--dry-run"),
    sarif: values.has("--sarif"),
    check: values.has("--check"),
    stopFile: values.get("--stop-file") ?? null,
    manifest,
    alone,
    tasks,
    replicates: values.get("--replicates") ?? null,
    system: values.get("--system") ?? null,
    revision: values.get("--revision") ?? null,
    dataset: values.get("--dataset") ?? null,
    version: values.get("--version") ?? null,
    seed: values.get("--seed") ?? null,
    trial: values.get("--trial") ?? null,
    model: values.get("--model") ?? "model",
    depth: values.get("--depth") ?? null,
    budget: values.get("--budget") ?? null,
    parallel: values.get("--parallel") ?? null,
    resume: values.get("--resume") ?? null,
    bound: values.get("--bound") ?? null,
    confidence: values.get("--confidence") ?? null,
    out: values.get("--out") ?? null,
  };
}

/** Write lines with the platform's line endings, as Python and .NET print them. */
function say(stream: NodeJS.WriteStream, text: string): void {
  stream.write(`${text}\n`.replaceAll("\n", EOL));
}

function print(...parts: unknown[]): void {
  say(process.stdout, parts.map(String).join(" "));
}

/** A definition's keys in ordinal order, including the nested checks and faults. */
function sortedKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortedKeys);
  if (!isObject(value)) return value;
  return Object.fromEntries(Object.keys(value).sort().map((key) => [key, sortedKeys(value[key])]));
}

/** The --manifest KEY=VALUE entries, checked as a run's manifest is. */
function manifestOf(entries: readonly string[]): Record<string, string> {
  return checkManifest(
    ordered(
      entries.map((item) => {
        const equals = item.indexOf("=");
        if (equals < 0) throw new ValidationError("Use --manifest KEY=VALUE");
        return [item.slice(0, equals), item.slice(equals + 1)];
      }),
    ),
  );
}

function withSeed(plan: Experiment, seed: number): Experiment {
  return plan.withSeed(seed);
}

/** What the declared sampling lets a pass claim, before anything runs. */
function samplingLines(plan: Experiment): string[] {
  if (plan.sampling === "scripted") return ["  sampling: scripted; a pass rules out no failure rate"];
  if (plan.sampling === null) return [];
  if (plan.tolerance === null || plan.confidence === null) {
    return [
      "  sampling: independent with no tolerance; every run is incomplete " +
        "until the definition states one",
    ];
  }
  const percent = (points: number): string =>
    `${Math.floor(points / 100)}.${String(points % 100).padStart(2, "0")}%`;
  const need = required(plan.tolerance, plan.confidence);
  const line =
    `  sampling: independent; at most ${percent(plan.tolerance)} failures at ` +
    `${percent(plan.confidence)} confidence needs ${need} evaluable treatments, ` +
    `and this run plans ${plan.trials}`;
  if (need <= plan.trials) return [line];
  const runs = Math.ceil(need / plan.trials);
  const advice =
    runs <= MAX_POOL
      ? `pool at least ${runs} complete runs with seeds distinct modulo 10,000, or plan more trials`
      : `plan at least ${Math.ceil(need / MAX_POOL)} trials per run: a pool holds at most ${MAX_POOL} runs`;
  return [line, `  a run alone is incomplete (too_few): ${advice}`];
}

/** The resolved design, for a reviewer to approve before anything runs. */
function planLines(plan: Experiment): string[] {
  const lines = [
    `Dry run: ${plan.name} on ${plan.target}: ${plan.trials} control/treatment ` +
      `pairs, seed ${plan.seed}, at most ${plan.maxCalls} calls and ` +
      `${plan.deadlineMs} ms per arm`,
  ];
  plan.faults.forEach((f, index) => {
    if (f.kind === "outage") {
      const members = (plan.domains.find((d) => d.name === f.domain) as Domain).operations;
      const when = [`calls ${f.start}..${f.end}`, `at most ${f.limit} failed calls`];
      if (f.after) when.push(`after mark ${f.after}`);
      if (f.until) when.push(`until mark ${f.until}`);
      if (f.ms) when.push(`for ${f.ms} virtual ms`);
      lines.push(`  fault ${index + 1}: outage of ${f.domain} (${members.join(", ")}); ${when.join(", ")}`);
      return;
    }
    const where = f.operation + (f.agent ? ` by ${f.agent}` : "");
    const when = [
      f.invocation ? `invocation ${f.invocation}` : "every invocation",
      `calls ${f.start}..${f.end}`,
      `at most ${f.limit}`,
      `chance ${f.chance / 100}%`,
    ];
    if (f.after) when.push(`after mark ${f.after}`);
    const effect = f.ms
      ? `${f.ms} ms`
      : f.value
        ? `value ${f.value}`
        : f.calls
          ? `after ${f.calls} calls`
          : "";
    lines.push(
      `  fault ${index + 1}: ${f.kind} ${effect} on ${where}; ${when.join(", ")}`.replaceAll(
        "  on",
        " on",
      ),
    );
  });
  plan.checks.forEach((c, index) => {
    const { kind: _, ...detail } = c.document();
    lines.push(`  check ${index + 1}: ${c.kind} ${pythonJson(detail)}`);
  });
  if (plan.timed) {
    lines.push(
      "  virtual time: delays and waits advance each arm's clock without waiting, and every event records it",
    );
  }
  lines.push(...samplingLines(plan));
  return lines;
}

/** The first Ctrl+C stops at the next operation and keeps the evidence; the second exits. */
async function cooperatively<T>(work: (stop: () => boolean) => Promise<T>, stopFile: string | null): Promise<T> {
  let stopping = false;
  const cancel = (): void => {
    say(process.stderr, "perturb: cancelled; no record written");
    process.exit(3);
  };
  const interrupt = (): void => {
    stopping = true;
    say(process.stderr, "perturb: stopping at the next operation");
    process.once("SIGINT", cancel);
  };
  process.once("SIGINT", interrupt);
  try {
    return await work(() => stopping || (stopFile !== null && existsSync(stopFile)));
  } finally {
    process.removeListener("SIGINT", interrupt);
    process.removeListener("SIGINT", cancel);
  }
}

function replay(result: Run): void {
  for (const row of result.results) {
    print(row.trial, row.arm, row.outcome, ...row.issues);
    for (const e of row.events) {
      print(
        e.seq,
        e.agent,
        e.kind,
        e.name,
        e.rule,
        ...(e.call ? ["call", e.call] : []),
        ...(e.stop ? ["stop"] : []),
        ...(e.exposure !== null && e.exposure !== "applied" ? [e.exposure] : []),
        ...(e.gather ? ["gather"] : []),
        ...(e.time !== null ? ["at", e.time] : []),
      );
    }
    row.facts.forEach((f, index) => {
      print(
        "fact",
        index + 1,
        f.role,
        ...SLOTS.flatMap((slot) => (f[slot] ? [slot, f[slot]] : [])),
        ...(f.complete ? [] : ["incomplete"]),
        "anchor",
        f.anchor,
        ...(f.call ? ["call", f.call] : []),
      );
    });
    const numbers = result.design.checks.flatMap((c, index) => (DECIDED.has(c.kind) ? [index + 1] : []));
    // A row without a decision, such as an aborted one, has none.
    row.decisions.forEach((d, index) => {
      const n = numbers[index];
      if (n === undefined) return;
      print(
        "decision",
        `check-${n}`,
        d.passed === null ? "unknown" : d.passed ? "passed" : "failed",
        d.reason,
        ...(d.fact ? ["fact", d.fact] : []),
        ...(d.reference ? ["reference", d.reference] : []),
      );
    });
  }
  const value = result.assurance;
  if (value !== null) print(assuranceText(value));
}

/**
 * A path as Python's str(pathlib.Path(path)) writes it: the platform's
 * separator, without "." segments or repeated separators, but with "..".
 */
function pathlib(path: string): string {
  const text = sep === "\\" ? path.replaceAll("/", "\\") : path;
  const root = sep === "/" && /^\/\/(?!\/)/.test(text) ? "//" : parsePath(text).root;
  const parts = text
    .slice(root.length)
    .split(sep)
    .filter((part) => part !== "" && part !== ".");
  return root + parts.join(sep) || ".";
}

/** As Python's str(pathlib.Path(directory) / name). */
function child(directory: string, name: string): string {
  const base = pathlib(directory);
  if (base === ".") return name;
  return base.endsWith(sep) || /^[A-Za-z]:$/.test(base) ? base + name : base + sep + name;
}

/** The order of two names' code points, as Python compares str; a lone surrogate is its own code point. */
function codePoints(a: string, b: string): number {
  const [x, y] = [[...a], [...b]];
  for (let i = 0; i < Math.min(x.length, y.length); i += 1) {
    const difference = (x[i] as string).codePointAt(0)! - (y[i] as string).codePointAt(0)!;
    if (difference !== 0) return difference;
  }
  return x.length - y.length;
}

/** The regular files of a folder whose names end in .json (in any case on Windows), in code point order. */
function definitions(path: string): string[] {
  if (!statSync(path).isDirectory()) return [pathlib(path)];
  const fold = (name: string): string => (process.platform === "win32" ? name.toLowerCase() : name);
  // statSync follows a link, as Python's is_file does; a broken one is no file.
  const file = (name: string): boolean => statSync(join(path, name), { throwIfNoEntry: false })?.isFile() === true;
  return readdirSync(path)
    .filter((name) => fold(name).endsWith(".json") && file(name))
    .sort(codePoints)
    .map((name) => child(path, name));
}

function faultText(f: Fault): string {
  return named(exact(f));
}

/** The exploration in a few lines: its verdict, then each finding's faults. */
function findings(found: Exploration): string[] {
  const head = `${found.design.name} ${found.variant}`;
  if (found.control !== "passed") {
    return [`${head} control ${found.control}: the control must pass to explore`];
  }
  const count = found.candidates.length;
  const numbers = found.candidates.flatMap((c, n) => (c.verdict === "violation" ? [n + 1] : []));
  const plural = (n: number): string => (n !== 1 ? "s" : "");
  const sized = found.boundary !== null && found.boundary.size > 0;
  const lines = [
    `${head} explored ${count} candidate${plural(count)} of up to ` +
      `${found.depth} fault${plural(found.depth)}: ${found.verdict}, ` +
      `${numbers.length} finding${plural(numbers.length)}` +
      (found.complete
        ? ""
        : sized
          ? "; the size of explore.json ended the search"
          : "; the budget or a stop ended the search"),
  ];
  numbers.forEach((number, n) => {
    const c = found.candidates[number - 1] as Candidate;
    lines.push(`  finding-${n + 1}.json: ${c.faults.map(faultText).join(" then ")}: ${c.issues.join(" ")}`);
  });
  const b = found.boundary;
  if (b !== null) {
    lines.push(
      `  searched ${b.attempted} of ${b.eligible} eligible fault sets: ` +
        `${b.passed} passed, ${b.violation} violation, ${b.incomplete} incomplete, ` +
        `${b.ineffective} placement${b.ineffective !== 1 ? "s" : ""} changed nothing; ` +
        `every fault applied in ${b.exposed}`,
    );
    lines.push(
      `  omitted ${b.superset} superset, ${b.budget} over budget, ` +
        `${b.stopped} stopped${b.size > 0 ? `, ${b.size} past the size limit` : ""}; ` +
        `not eligible: ${b.incompatible} incompatible placements, ${b.varied} varied calls` +
        (b.alone.length > 0 ? `, ${b.combined} combining a fault on ${b.alone.join(" or ")} with another` : ""),
    );
  }
  return lines;
}

const SEMANTIC_ACTIONS = ["run", "explore", "verify", "verify-search"];
/** The roles whose facts a policy pair prints. */
const PAIR_ROLES = ["meal", "lodging", "abstain", "route", "delivered"];

/** At most limit bytes of a file, as Python's stream.read(limit): the reader refuses what is too long. */
function head(path: string, limit: number): Uint8Array {
  const fd = openSync(path, "r");
  try {
    const data = new Uint8Array(limit);
    let size = 0;
    while (size < limit) {
      const n = readSync(fd, data, size, limit - size, null);
      if (n === 0) break;
      size += n;
    }
    return data.subarray(0, size);
  } finally {
    closeSync(fd);
  }
}

/**
 * A definition of a built-in target, read with the custom kinds its host
 * registers, and those kinds' handlers.
 */
function definition(path: string): [Experiment, Map<string, Intervention>] {
  // Experiment.load gives the errors of a file this cannot read.
  let raw: unknown = null;
  try {
    raw = decode(utf8(head(path, 65536)));
  } catch {
    raw = null;
  }
  const target = raw !== null && typeof raw === "object" && !Array.isArray(raw) ? (raw as Record<string, unknown>)["target"] : undefined;
  const hosted = typeof target === "string" ? kinds(target) : new Map<string, Intervention>();
  return [Experiment.load(path, { custom: new Set(hosted.keys()) }), hosted];
}

/** The phases the hosted kinds' handlers declare. */
function phasesOf(hosted: ReadonlyMap<string, Intervention>): Map<string, Phase> {
  return new Map([...hosted].map(([kind, handler]) => [kind, phaseOf(handler)]));
}

/** What a semantic run or search printed: its verdict, then each case's rows, facts and decisions. */
function semanticLines(result: SemanticRun | SemanticSearch): string[] {
  const lines = [`semantic ${result.variant} ${result.verdict}`];
  let runs: readonly SemanticRun[] = [];
  if (result instanceof SemanticSearch) {
    const doc = result.document();
    lines.push(
      ["eligible", "attempted", "observed", "passed", "violated", "unknown"].map((k) => `${k}=${doc[k]}`).join(" "),
    );
    runs = result.runs;
  } else {
    runs = [result];
  }
  for (const record of runs) {
    const plan = record.design;
    lines.push(`${plan.profile} ${plan.case} ${record.verdict}`);
    const names = plan.checks();
    const pair = names.includes("pair");
    if (pair) {
      lines.push(plan.case === "preserve" ? "  reorder: meal to meal, same route" : "  conflicting revision: meal to abstain");
    }
    record.results.forEach((row, n) => {
      lines.push(`${row.trial} ${row.arm} ${row.outcome} ${row.issues.join(" ")}`.trimEnd());
      if (pair) {
        record.facts[n]?.forEach((f, i) => {
          if (PAIR_ROLES.includes(f.role)) {
            lines.push(
              `  fact=${i + 1} ${f.role} value=${f.value} unit=${f.unit} source=${f.source} revision=${f.revision}`,
            );
          }
        });
      }
      record.decisions[n]?.forEach((d, i) => {
        if (d.passed !== true) {
          lines.push(`  ${i + 1} ${names[i]}: ${d.reason} fact=${d.fact} reference=${d.reference}`);
        }
      });
    });
  }
  return lines;
}

async function main(argv: readonly string[]): Promise<number> {
  const [command, ...rest] = argv;
  if (command === undefined || command === "-h" || command === "--help") {
    say(command === undefined ? process.stderr : process.stdout, USAGE);
    return command === undefined ? 2 : 0;
  }
  if (command === "--version") {
    say(process.stdout, `perturb ${SDK_VERSION}`);
    return 0;
  }
  // The parser whose usage error argparse would report.
  let prog = `perturb ${command}`;
  try {
    if (!COMMANDS.includes(command)) {
      prog = "perturb";
      throw new UsageError(`argument command: invalid choice: '${command}' (choose from ${COMMANDS.join(", ")})`);
    }
    if (command === "semantic") {
      const [action, ...tail] = rest;
      if (action === "-h" || action === "--help") throw new Help();
      if (action === undefined) throw new UsageError("the following arguments are required: action");
      if (!SEMANTIC_ACTIONS.includes(action)) {
        throw new UsageError(
          `argument action: invalid choice: '${action}' (choose from ${SEMANTIC_ACTIONS.join(", ")})`,
        );
      }
      prog = `perturb semantic ${action}`;
      const options = parse(`semantic ${action}`, tail);
      if (action === "run" || action === "explore") claim(options.out ?? "perturb-out", "semantic");
      const limit =
        action === "verify" ? SEMANTIC_LIMIT : action === "verify-search" ? 2 * SEMANTIC_LIMIT + 65536 : 65536;
      const data = head(options.path, limit + 1);
      let result: SemanticRun | SemanticSearch;
      if (action === "verify") {
        result = SemanticRun.parse(data);
      } else if (action === "verify-search") {
        result = SemanticSearch.parse(data);
      } else if (action === "explore") {
        const budget = options.budget === null ? 2 : Number(options.budget);
        result = await cooperatively(
          (stop) => exploreSemantic(data, { variant: options.variant, budget, stop }),
          options.stopFile,
        );
      } else {
        const plan = SemanticPlan.parse(data);
        result = await cooperatively((stop) => runSemantic(plan, { variant: options.variant, stop }), options.stopFile);
      }
      const summary = semanticLines(result).join("\n");
      if (action === "run" || action === "explore") {
        const outputs = new Map<string, string>();
        if (result instanceof SemanticSearch) {
          result.findings.forEach((finding, i) => {
            outputs.set(`finding-${i + 1}.json`, pythonJson(finding.document(), "compact"));
          });
        }
        outputs.set(result instanceof SemanticSearch ? "explore.json" : "run.json", pythonJson(result.document(), "compact"));
        reportSemantic(options.out ?? "perturb-out", outputs, summary);
      }
      print(summary);
      return exitCode(result);
    }
    const args = parse(command, rest);
    if (command === "init") {
      const directory = "experiments";
      const path = child(directory, "refund.json");
      if (!existsSync(directory) || !statSync(directory).isDirectory()) mkdirSync(directory);
      writeFileSync(path, readFileSync(new URL("./refund.json", import.meta.url)), { flag: "wx" });
      print(`Created ${path}`);
      return 0;
    }
    if (command === "plan-campaign") {
      const [design] = definition(args.path);
      const plan = planCampaign(
        design, args.tasks, Number(args.replicates),
        { id: args.system!, revision: args.revision! },
        { id: args.dataset!, version: args.version! },
      );
      const out = args.out!;
      mkdirSync(dirname(out), { recursive: true });
      writeFileSync(out, JSON.stringify(plan), { flag: "wx" });
      print(pathlib(out));
      return 0;
    }
    if (command === "verify-campaign") {
      const out = args.out!;
      claimCampaign(out, args.positional);
      const result = verifyCampaign(args.positional[0]!, args.positional.slice(1));
      reportCampaign(out, result, args.positional);
      print(assuranceText(result.assurance));
      if (result.reasons.length > 0) print(`Reasons: ${result.reasons.join(", ")}`);
      print(child(out, "campaign.json"));
      return exitCode(result);
    }
    if (command === "compare-campaign") {
      const out = args.out ?? "perturb-campaign-comparison";
      claim(out, "comparison");
      const output = join(out, "comparison.json");
      if (resolve(output) === resolve(args.positional[0]!) || resolve(output) === resolve(args.path)) {
        throw new ValidationError("comparison.json would replace a campaign input");
      }
      const before = readCampaignResult(
        decode(utf8(boundedRead(args.positional[0]!, 16 * 1024 * 1024, "Campaign result"))),
      );
      const after = readCampaignResult(decode(utf8(boundedRead(args.path, 16 * 1024 * 1024, "Campaign result"))));
      if (before.name !== after.name) throw new ValidationError("Compare campaign results with the same name");
      if (before.keys.size !== after.keys.size || [...before.keys].some((key) => !after.keys.has(key))) {
        throw new ValidationError("Campaign results must contain the same task, replicate and trial cells");
      }
      const text = campaignComparisonJson(
        before.name,
        before.plan,
        before.verdict,
        after.plan,
        after.verdict,
        before.outcomes,
        after.outcomes,
        before.outcomes.size < before.planned || after.outcomes.size < after.planned,
      );
      reportCampaignComparison(out, text);
      const paired = (JSON.parse(text) as { paired: { verdict: string } }).paired;
      print(`${before.name} campaign comparison ${paired.verdict}`);
      print(output);
      return after.verdict === "passed" ? 0 : after.verdict === "violation" ? 1 : 3;
    }
    if (command === "distill") {
      const plan = distill(args.path, Number(args.trial), args.model);
      const doc = { ...plan.definition(), faults: plan.faults.map(exact) };
      const text = `${pythonJson(sortedKeys(doc), "indented")}\n`;
      if (text.length > 65536) throw new ValidationError("Distilled definition exceeds 64 KiB");
      const path = pathlib(args.out!);
      writeFileSync(path, text, { encoding: "utf8", flag: "wx" });
      print(`Created ${path}`);
      return 0;
    }
    if (command === "pool") {
      const records = args.positional;
      const sides = args.before === null ? [records] : [records, args.before];
      if (sides.some((side) => side.length > MAX_POOL)) throw new ValidationError(`Pool 1 to ${MAX_POOL} records`);
      if (args.confidence !== null && args.bound === null) throw new ValidationError("--confidence needs --bound");
      const bound = args.bound === null ? null : Number(args.bound);
      const confidence = args.confidence === null ? 9500 : Number(args.confidence);
      if (bound !== null) assurance(bound, confidence, 0, 0, 0, 0, "passed");
      const out = args.out ?? "perturb-pool";
      claim(out, "pool");
      const after = records.map((path) => readRecord(path));
      const earlier = (args.before ?? []).map((path) => readRecord(path));
      const summary = reportPool(after, out, earlier.length > 0 ? earlier : null, { bound, confidence });
      if (earlier.length > 0) {
        print("Before:", statisticsJson(pool(earlier).statistics));
        print("Change:", comparisonJson(comparison(earlier, after)));
      }
      const first = after[0] as Run;
      print(first.name, first.variant, `pool of ${summary.runs} runs`, summary.verdict, statisticsJson(summary.statistics));
      if (summary.assurance !== undefined) print(assuranceText(summary.assurance));
      print(child(out, "pool.json"));
      return exitCode(summary.assurance ?? summary);
    }
    if (command === "explore") {
      const out = args.out ?? "perturb-explore";
      claim(out, "exploration");
      const manifest = manifestOf(args.manifest);
      const resume = args.resume === null ? undefined : readExploration(args.resume);
      const [plan, hosted] = definition(args.path);
      requireRunnable(plan);
      const [scenario, ops] = builtin(plan.target, args.variant);
      const depth = args.depth === null ? 2 : Number(args.depth);
      const budget = args.budget === null ? 256 : Number(args.budget);
      const parallel = args.parallel === null ? 1 : Number(args.parallel);
      if (!Number.isInteger(depth) || depth < 1 || depth > 16) {
        throw new ValidationError("depth must be from 1 to 16");
      }
      if (!Number.isInteger(budget) || budget < 1 || budget > 10000) {
        throw new ValidationError("budget must be from 1 to 10000");
      }
      if (!Number.isInteger(parallel) || parallel < 1 || parallel > 64) {
        throw new ValidationError("parallel must be from 1 to 64");
      }
      const settings: Omit<ExploreRunOptions, "resume" | "stop" | "signal"> = {
        target: plan.target,
        operations: ops,
        variant: args.variant,
        depth,
        budget,
        parallel,
        interventions: hosted,
        alone: args.alone,
        ...(args.manifest.length > 0 ? { manifest } : {}),
      };
      if (resume !== undefined) validateExplorationResume(plan, settings, resume);
      const found = await cooperatively(
        (stop) =>
          exploreVerified(plan, scenario, {
            ...settings,
            stop,
            ...(resume !== undefined ? { resume } : {}),
          }),
        args.stopFile,
      );
      reportExploration(found, out, args.sarif ? { sarif: args.path } : {});
      for (const line of findings(found)) print(line);
      print(child(out, "explore.html"));
      return exitCode(found);
    }
    if (command === "verify-search") {
      const found = readExploration(args.path);
      for (const line of findings(found)) print(line);
      return exitCode(found);
    }
    if (command === "compare-search") {
      const out = args.out ?? "perturb-changes";
      claim(out, "comparison");
      const changes = reportSearchComparison(
        readExploration(args.positional[0] as string),
        readExploration(args.path),
        out,
        args.sarif ? { sarif: args.path } : {},
      );
      for (const line of searchLines(changes)) print(line);
      print(child(out, "changes.json"));
      return exitCode(changes);
    }
    if (command === "migrate") {
      if (args.check && args.out !== null) throw new ValidationError("--check writes nothing; leave out --out");
      // Every definition is read and migrated before anything is written, so
      // an invalid one leaves every file as it was.
      const paths = definitions(args.path);
      if (paths.length === 0) throw new ValidationError("Provide at least one experiment JSON file");
      const folder = statSync(args.path).isDirectory();
      const found = paths.map((path) => {
        try {
          const migration = migrate(head(path, 65537));
          return { path, migration, text: migration.text() };
        } catch (error) {
          if (error instanceof ValidationError) throw new ValidationError(`${path}: ${error.message}`);
          throw error;
        }
      });
      let outdated = false;
      for (const { path, migration, text } of found) {
        outdated ||= !migration.current;
        if (args.check) {
          print(migration.current ? `Current: ${path}` : `Outdated: ${path} (${migration.source})`);
        } else if (args.out === null && migration.current) {
          print(`Current: ${path}`);
        } else {
          const into = args.out !== null && (folder || statSync(args.out, { throwIfNoEntry: false })?.isDirectory() === true);
          const target = args.out === null ? path : into ? child(args.out, basename(path)) : pathlib(args.out);
          mkdirSync(dirname(target), { recursive: true });
          const temporary = join(dirname(target), `.${basename(target)}.${process.pid}.tmp`);
          try {
            writeFileSync(temporary, text.replaceAll("\n", EOL), "utf8");
            renameSync(temporary, target);
          } catch (error) {
            rmSync(temporary, { force: true });
            throw error;
          }
          const line = migration.current ? `Current: ${path}, copied` : `Migrated: ${path} (${migration.source})`;
          print(args.out === null ? line : `${line} to ${target}`);
        }
        for (const change of migration.changes) print(`  ${change}`);
      }
      return args.check && outdated ? 1 : 0;
    }
    if (command === "validate") {
      const paths = definitions(args.path);
      if (paths.length === 0) throw new ValidationError("Provide at least one experiment JSON file");
      for (const path of paths) {
        const [plan, hosted] = definition(path);
        const [, ops] = builtin(plan.target, "fixed");
        plan.validate(plan.target, ops, { custom: new Set(hosted.keys()), phases: phasesOf(hosted) });
        const legacy = decode(utf8(boundedRead(path, 65536, "Experiment")))["apiVersion"] === LEGACY;
        print(`Valid: ${path}${legacy ? ` (legacy ${LEGACY}; runs use the current contract)` : ""}`);
      }
      return 0;
    }
    let result: Run;
    let before: Run | null = null;
    if (command === "run") {
      const manifest = manifestOf(args.manifest);
      if (!args.dryRun) claim(args.out ?? "perturb-out", "report");
      const [loaded, hosted] = definition(args.path);
      requireRunnable(loaded);
      let plan = loaded;
      if (args.seed !== null) plan = withSeed(plan, integer(Number(args.seed), 0, 1000000));
      const [scenario, ops] = builtin(plan.target, args.variant);
      if (args.dryRun) {
        plan.validate(plan.target, ops, { custom: new Set(hosted.keys()), phases: phasesOf(hosted) });
        for (const line of planLines(plan)) print(line);
        return 0;
      }
      result = await cooperatively(
        (stop) =>
          run(plan, scenario, {
            target: plan.target,
            operations: ops,
            variant: args.variant,
            stop,
            interventions: hosted,
            manifest,
          }),
        args.stopFile,
      );
    } else {
      if (command !== "replay") claim(args.out ?? "perturb-out", "report");
      result = readRecord(args.path);
      if (command === "replay") {
        replay(result);
        return exitCode(result);
      }
      if (command === "compare") {
        before = readRecord(args.positional[0] as string);
        const change = comparison(before, result);
        print("Before:", statisticsJson(statistics(before)));
        print("Change:", comparisonJson(change));
      }
    }
    report(result, args.out ?? "perturb-out", before, args.sarif ? { sarif: args.path } : {});
    print(
      result.name,
      result.variant,
      result.passed ? "Passed" : "Not passed",
      statisticsJson(statistics(result)),
    );
    for (const row of result.results) {
      if (row.outcome !== "Passed") print(" ", explain(row, result.design));
    }
    const value = result.assurance;
    if (value !== null) print(assuranceText(value));
    print(child(args.out ?? "perturb-out", "report.html"));
    return exitCode(result);
  } catch (error) {
    if (error instanceof Help) {
      say(process.stdout, USAGE);
      return 0;
    }
    if (error instanceof UsageError) {
      // argparse reports arguments left over after every parser from the top-level one.
      const parser = error.message.startsWith("unrecognized arguments:") ? "perturb" : prog;
      say(process.stderr, `${USAGE}\n${parser}: error: ${error.message}`);
      return 2;
    }
    const system = error instanceof Error && typeof (error as { code?: unknown }).code === "string";
    if (error instanceof ValidationError || system) {
      say(process.stderr, `perturb: ${(error as Error).message}`);
      return 2;
    }
    throw error;
  }
}

process.exitCode = await main(process.argv.slice(2));
