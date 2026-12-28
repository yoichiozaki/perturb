#!/usr/bin/env node
/**
 * The perturb command line of the TypeScript SDK: validate, run, replay and
 * report, with the output and exit codes of the Python and .NET command
 * lines (0 passed, 1 a check was violated, 2 invalid input, 3 evidence
 * incomplete). Commands of later slices of the roadmap are refused.
 */

import { existsSync, readdirSync, statSync } from "node:fs";
import { EOL } from "node:os";
import { parse as parsePath, sep } from "node:path";

import { assuranceText, required, run, type Run } from "./engine.js";
import { explore, type Candidate, type Exploration } from "./exploration.js";
import {
  Experiment,
  LEGACY,
  ValidationError,
  boundedRead,
  checkManifest,
  decode,
  integer,
  ordered,
  unsupported,
  utf8,
  SLOTS,
  type Domain,
  type Fault,
} from "./model.js";
import { DECIDED } from "./obligations.js";
import { readExploration, readRecord } from "./reader.js";
import {
  MAX_POOL,
  explain,
  exitCode,
  pythonJson,
  report,
  reportExploration,
  statistics,
  statisticsJson,
} from "./report.js";
import { builtin } from "./targets.js";

const USAGE = `usage: perturb {validate,run,replay,report,explore,verify-search} ...

Run Perturb experiments on the built-in simulations and read records.

  validate PATH          check definitions in a file or directory
  run PATH               run a definition against a built-in simulation
      [--variant {fixed,broken}] [--dry-run] [--stop-file PATH]
      [--manifest KEY=VALUE] [--seed N] [--out DIR]
  replay PATH            verify a record and print its trace without re-running
  report PATH [--out DIR]
                         write HTML, JUnit and statistics for a record
  explore PATH           search the faults a definition allows for minimal sets
      [--variant {fixed,broken}] [--depth N] [--budget N] [--out DIR]
                         that violate it
  verify-search PATH     verify a perturb.dev/v3alpha1 explore.json and print
                         the space it searched

Exit codes: 0 passed, 1 a check was violated, 2 invalid input, 3 evidence incomplete.`;

const LATER = new Set(["init", "compare", "pool", "semantic"]);
const COMMANDS = ["validate", "run", "replay", "report", "explore", "verify-search"];

interface Options {
  readonly path: string;
  readonly variant: string;
  readonly dryRun: boolean;
  readonly stopFile: string | null;
  readonly manifest: readonly string[];
  readonly seed: string | null;
  readonly depth: string | null;
  readonly budget: string | null;
  readonly out: string | null;
}

class UsageError extends Error {}

/** Parse a command's arguments as argparse would, refusing a repeated option. */
function parse(command: string, args: readonly string[]): Options {
  const allowed: Record<string, readonly string[]> = {
    validate: [],
    replay: [],
    "verify-search": [],
    report: ["--out"],
    run: ["--variant", "--dry-run", "--stop-file", "--manifest", "--seed", "--out"],
    explore: ["--variant", "--depth", "--budget", "--out"],
  };
  const known = allowed[command] ?? [];
  const values = new Map<string, string>();
  const manifest: string[] = [];
  const positional: string[] = [];
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i] as string;
    if (arg === "--") {
      positional.push(...args.slice(i + 1));
      break;
    }
    if (!arg.startsWith("--") || arg === "-") {
      if (arg.startsWith("-") && !/^-[0-9]/.test(arg) && arg !== "-") {
        throw new UsageError(`unrecognized arguments: ${arg}`);
      }
      positional.push(arg);
      continue;
    }
    const equals = arg.indexOf("=");
    const name = equals < 0 ? arg : arg.slice(0, equals);
    if (!known.includes(name)) throw new UsageError(`unrecognized arguments: ${arg}`);
    if (name === "--dry-run") {
      if (equals >= 0) throw new UsageError("argument --dry-run: ignored explicit argument");
      if (values.has(name)) throw new UsageError("option --dry-run specified more than once");
      values.set(name, "");
      continue;
    }
    let value: string;
    if (equals >= 0) {
      value = arg.slice(equals + 1);
    } else {
      const next = args[i + 1];
      if (next === undefined || (next.startsWith("-") && !/^-[0-9]/.test(next))) {
        throw new UsageError(`argument ${name}: expected one argument`);
      }
      value = next;
      i += 1;
    }
    if (name === "--manifest") {
      manifest.push(value);
      continue;
    }
    if (values.has(name)) throw new UsageError(`option ${name} specified more than once`);
    values.set(name, value);
  }
  if (positional.length !== 1) {
    throw new UsageError(
      positional.length === 0
        ? "the following arguments are required: path"
        : `unrecognized arguments: ${positional.slice(1).join(" ")}`,
    );
  }
  const variant = values.get("--variant") ?? "fixed";
  if (variant !== "fixed" && variant !== "broken") {
    throw new UsageError(`argument --variant: invalid choice: '${variant}' (choose from fixed, broken)`);
  }
  const seed = values.get("--seed") ?? null;
  for (const name of ["--seed", "--depth", "--budget"]) {
    const value = values.get(name);
    if (value !== undefined && !/^-?[0-9]+$/.test(value)) {
      throw new UsageError(`argument ${name}: invalid integer: '${value}'`);
    }
  }
  return {
    path: positional[0] as string,
    variant,
    dryRun: values.has("--dry-run"),
    stopFile: values.get("--stop-file") ?? null,
    manifest,
    seed,
    depth: values.get("--depth") ?? null,
    budget: values.get("--budget") ?? null,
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
    const effect = f.ms ? `${f.ms} ms` : f.value ? `value ${f.value}` : "";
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
  // Python's Path("") is the current folder, which exists.
  const marker = stopFile === "" ? "." : stopFile;
  try {
    return await work(() => stopping || (marker !== null && existsSync(marker)));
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

function definitions(path: string): string[] {
  if (!statSync(path).isDirectory()) return [pathlib(path)];
  const fold = (name: string): string => (process.platform === "win32" ? name.toLowerCase() : name);
  return readdirSync(path)
    .filter((name) => fold(name).endsWith(".json"))
    .sort((a, b) => (fold(a) < fold(b) ? -1 : fold(a) > fold(b) ? 1 : 0))
    .map((name) => child(path, name));
}

function faultText(f: Fault): string {
  const effect = f.ms ? ` ${f.ms} ms` : f.value ? ` ${f.value}` : "";
  return `${f.kind}${effect} on ${f.operation} #${f.invocation} by ${f.agent}`;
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
  const lines = [
    `${head} explored ${count} candidate${plural(count)} of up to ` +
      `${found.depth} fault${plural(found.depth)}: ${found.verdict}, ` +
      `${numbers.length} finding${plural(numbers.length)}` +
      (found.complete ? "" : "; the budget or a stop ended the search"),
  ];
  numbers.forEach((number, n) => {
    const c = found.candidates[number - 1] as Candidate;
    lines.push(`  finding-${n + 1}.json: ${c.faults.map(faultText).join(" then ")}: ${c.issues.join(" ")}`);
  });
  const b = found.boundary;
  if (b !== null) {
    lines.push(
      `  searched ${b.attempted} of ${b.eligible} eligible fault sets: ` +
        `${b.passed} passed, ${b.violation} violation, ${b.incomplete} incomplete; ` +
        `every fault applied in ${b.exposed}`,
    );
    lines.push(
      `  omitted ${b.superset} superset, ${b.budget} over budget, ` +
        `${b.stopped} stopped; not eligible: ${b.incompatible} incompatible ` +
        `placements, ${b.varied} varied calls`,
    );
  }
  return lines;
}

async function main(argv: readonly string[]): Promise<number> {
  const [command, ...rest] = argv;
  if (command === undefined || command === "-h" || command === "--help") {
    say(command === undefined ? process.stderr : process.stdout, USAGE);
    return command === undefined ? 2 : 0;
  }
  try {
    if (LATER.has(command)) unsupported(`The ${command} command`);
    if (!COMMANDS.includes(command)) {
      throw new UsageError(`invalid choice: '${command}'`);
    }
    if (rest.includes("-h") || rest.includes("--help")) {
      say(process.stdout, USAGE);
      return 0;
    }
    const args = parse(command, rest);
    if (command === "explore") {
      const plan = Experiment.load(args.path);
      const [scenario, ops] = builtin(plan.target, args.variant);
      const out = args.out ?? "perturb-explore";
      const found = await cooperatively(
        (stop) =>
          explore(plan, scenario, {
            target: plan.target,
            operations: ops,
            variant: args.variant,
            depth: args.depth === null ? 2 : Number(args.depth),
            budget: args.budget === null ? 256 : Number(args.budget),
            stop,
          }),
        null,
      );
      reportExploration(found, out);
      for (const line of findings(found)) print(line);
      print(child(out, "explore.html"));
      return exitCode(found);
    }
    if (command === "verify-search") {
      const found = readExploration(args.path);
      for (const line of findings(found)) print(line);
      return exitCode(found);
    }
    if (command === "validate") {
      const paths = definitions(args.path);
      if (paths.length === 0) throw new ValidationError("Provide at least one experiment JSON file");
      for (const path of paths) {
        const plan = Experiment.load(path);
        const [, ops] = builtin(plan.target, "fixed");
        plan.validate(plan.target, ops);
        const legacy = decode(utf8(boundedRead(path, 65536, "Experiment")))["apiVersion"] === LEGACY;
        print(`Valid: ${path}${legacy ? ` (legacy ${LEGACY}; runs use the current contract)` : ""}`);
      }
      return 0;
    }
    let result: Run;
    if (command === "run") {
      const manifest = checkManifest(
        ordered(
          args.manifest.map((item) => {
            const equals = item.indexOf("=");
            if (equals < 0) throw new ValidationError("Use --manifest KEY=VALUE");
            return [item.slice(0, equals), item.slice(equals + 1)];
          }),
        ),
      );
      let plan = Experiment.load(args.path);
      if (args.seed !== null) plan = withSeed(plan, integer(Number(args.seed), 0, 1000000));
      const [scenario, ops] = builtin(plan.target, args.variant);
      if (args.dryRun) {
        plan.validate(plan.target, ops);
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
            manifest,
          }),
        args.stopFile,
      );
    } else {
      result = readRecord(args.path);
      if (command === "replay") {
        replay(result);
        return exitCode(result);
      }
    }
    report(result, args.out ?? "perturb-out");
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
    if (error instanceof UsageError) {
      say(process.stderr, `${USAGE}\nperturb ${command}: error: ${error.message}`);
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
