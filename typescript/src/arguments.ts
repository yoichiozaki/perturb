/**
 * What the command lines share: perturb's (cli.ts) and the one a team runs on
 * its own harness (host.ts, ADR 0057). The grammar is the one argparse reads
 * for the Python command lines (ADR 0046): options before or after the paths,
 * --name value or --name=value, a repeated option refused, -- ending them.
 */

import { closeSync, openSync, readSync } from "node:fs";

import { ValidationError, checkManifest, ordered } from "./model.js";

/** The toy agents init --agent writes, by framework (ADR 0057); each is a template in scaffold. */
export const SCAFFOLDS: readonly string[] = ["plain", "openai", "openai-agents", "ai-sdk", "langgraph"];

export interface Options {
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
  /** A host's --case names, in the order given. */
  readonly cases: readonly string[];
  /** A host's --baseline folder. */
  readonly baseline: string | null;
  /** The toy agent init --agent writes. */
  readonly agent: string | null;
  /** A campaign plan's --task aliases, in the order given. */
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
  readonly work: string | null;
  readonly parallel: string | null;
  readonly resume: string | null;
  readonly minutes: string | null;
  readonly bound: string | null;
  readonly confidence: string | null;
  readonly out: string | null;
}

/** A usage error, which the command line reports as argparse does and exits 2. */
export class UsageError extends Error {}

/** -h or --help, met where argparse meets it: the command prints its usage and exits 0. */
export class Help extends Error {}

/** A negative number, which argparse reads as a value rather than an option (Python 3.11 to 3.13). */
const NEGATIVE = /^-[0-9]+$|^-[0-9]*\.[0-9]+$/;

/** Whether argparse reads arg as a value rather than as an option. */
function value(arg: string | undefined): boolean {
  return (
    arg !== undefined && (!arg.startsWith("-") || arg === "-" || NEGATIVE.test(arg) || arg.includes(" "))
  );
}

/** The integer options, which take an optional minus sign and ASCII digits only. */
const INTEGERS = [
  "--seed",
  "--trial",
  "--depth",
  "--budget",
  "--work",
  "--parallel",
  "--bound",
  "--confidence",
  "--replicates",
  "--minutes",
];

/** Space, tab, line feed, vertical tab, form feed and carriage return: what a blank --stop-file holds. */
const BLANK = /^[ \t\n\v\f\r]*$/;

/** What a host's explore, accept and gate read. */
const SEARCHING = [
  "--variant",
  "--case",
  "--depth",
  "--budget",
  "--work",
  "--parallel",
  "--minutes",
  "--stop-file",
  "--manifest",
];
/** What plan-campaign reads, all of it required. */
const PLANNING = ["--task", "--replicates", "--system", "--revision", "--dataset", "--version", "--out"];

/** The options argparse requires of a command, named after its missing paths. */
const REQUIRED: Readonly<Record<string, readonly string[]>> = {
  distill: ["--trial", "--out"],
  "plan-campaign": PLANNING,
  "verify-campaign": ["--out"],
  "host accept": ["--baseline"],
  "host gate": ["--baseline"],
};

/**
 * Parse a command's arguments as argparse would, refusing a repeated option.
 * Each option's value is checked as argparse converts it, when the option is
 * read, so an invalid value before -h or --help is an error and one after it
 * is not; arguments argparse does not recognize are reported at the end. A
 * host's commands are named host explore and so on, with the variants its
 * --variant chooses from, the first the default.
 */
export function parse(command: string, args: readonly string[], variants: readonly string[] | null = null): Options {
  const allowed: Record<string, readonly string[]> = {
    init: ["--agent"],
    validate: [],
    replay: [],
    distill: ["--trial", "--out", "--model"],
    "verify-search": [],
    report: ["--out", "--sarif"],
    compare: ["--out", "--sarif"],
    "compare-campaign": ["--out"],
    "compare-search": ["--out", "--sarif"],
    "plan-campaign": PLANNING,
    "verify-campaign": ["--out"],
    pool: ["--before", "--out", "--bound", "--confidence"],
    run: ["--variant", "--dry-run", "--stop-file", "--manifest", "--seed", "--out", "--sarif"],
    explore: ["--variant", "--depth", "--budget", "--work", "--parallel", "--resume", "--out", "--stop-file", "--manifest", "--alone", "--sarif"],
    "semantic run": ["--variant", "--out", "--stop-file"],
    "semantic explore": ["--variant", "--out", "--stop-file", "--budget"],
    "semantic verify": [],
    "semantic verify-search": [],
    migrate: ["--check", "--out"],
    // The commands of a team's own host (ADR 0057). A gate judges arms of the
    // current agent, which a saved search cannot prove, so it takes no --resume.
    "host capabilities": ["--variant"],
    "host explore": [...SEARCHING, "--resume", "--out"],
    "host accept": [...SEARCHING, "--resume", "--baseline"],
    "host gate": [...SEARCHING, "--baseline", "--out"],
    "host reproduce": ["--variant", "--out"],
  };
  const known = allowed[command] ?? [];
  const values = new Map<string, string>();
  const lists = new Map<string, string[]>([
    ["--manifest", []],
    ["--alone", []],
    ["--task", []],
    ["--case", []],
  ]);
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
    if (name === "--variant" && !(variants ?? ["fixed", "broken"]).includes(text)) {
      // Each parser lists its choices in the order it declares them.
      const choices =
        variants?.join(", ") ?? (command.startsWith("semantic ") ? "broken, fixed" : "fixed, broken");
      throw new UsageError(`argument --variant: invalid choice: '${text}' (choose from ${choices})`);
    }
    if (name === "--agent" && !SCAFFOLDS.includes(text)) {
      throw new UsageError(`argument --agent: invalid choice: '${text}' (choose from ${SCAFFOLDS.join(", ")})`);
    }
    if (name === "--stop-file" && BLANK.test(text)) {
      throw new UsageError("argument --stop-file: an empty path names no file");
    }
    const list = lists.get(name);
    if (list !== undefined) {
      list.push(text);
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
  const required = (names: readonly string[], count: number): void => {
    const given = (name: string): boolean => values.has(name) || (lists.get(name)?.length ?? 0) > 0;
    const missing = [...names.slice(count), ...(REQUIRED[command] ?? []).filter((name) => !given(name))];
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
    const none = command === "init" || (command.startsWith("host ") && command !== "host reproduce");
    const pair = command === "compare" || command === "compare-search" || command === "compare-campaign";
    const names = none ? [] : pair ? ["before", "path"] : command === "plan-campaign" ? ["DEFINITION"] : ["path"];
    const all = groups.flatMap(strip);
    required(names, all.length);
    left(all.slice(names.length));
    positional = all.map(([, arg]) => arg);
  }
  return {
    positional,
    path: positional[positional.length - 1] ?? "",
    before,
    variant: values.get("--variant") ?? variants?.[0] ?? "fixed",
    dryRun: values.has("--dry-run"),
    sarif: values.has("--sarif"),
    check: values.has("--check"),
    stopFile: values.get("--stop-file") ?? null,
    manifest: lists.get("--manifest") ?? [],
    alone: lists.get("--alone") ?? [],
    cases: lists.get("--case") ?? [],
    baseline: values.get("--baseline") ?? null,
    agent: values.get("--agent") ?? null,
    tasks: lists.get("--task") ?? [],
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
    work: values.get("--work") ?? null,
    parallel: values.get("--parallel") ?? null,
    resume: values.get("--resume") ?? null,
    minutes: values.get("--minutes") ?? null,
    bound: values.get("--bound") ?? null,
    confidence: values.get("--confidence") ?? null,
    out: values.get("--out") ?? null,
  };
}

/** The --manifest KEY=VALUE entries, checked as a run's manifest is. */
export function manifestOf(entries: readonly string[]): Record<string, string> {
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

/** At most limit bytes of a file, as Python's stream.read(limit): the reader refuses what is too long. */
export function head(path: string, limit: number): Uint8Array {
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

/** The order of two names' code points, as Python compares str; a lone surrogate is its own code point. */
export function codePoints(a: string, b: string): number {
  const [x, y] = [[...a], [...b]];
  for (let i = 0; i < Math.min(x.length, y.length); i += 1) {
    const difference = (x[i] as string).codePointAt(0)! - (y[i] as string).codePointAt(0)!;
    if (difference !== 0) return difference;
  }
  return x.length - y.length;
}
