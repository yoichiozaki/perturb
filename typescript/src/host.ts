/**
 * Runs an attached agent's harness from the team's own command line (ADR
 * 0057). The team's program passes its harness; nothing is loaded dynamically
 * (ADR 0003):
 *
 *     // perturb-host.ts, in the team's repository
 *     import { runHost } from "perturb-agents/host";
 *     import { support } from "./tests/support.ts"; // variant -> Harness
 *     process.exitCode = await runHost(support, { variants: ["main"] });
 *
 * capabilities prints what the harness can fault. explore searches every case,
 * or the --case ones, and writes one folder per case. accept writes a complete
 * search as the baseline. gate searches again, compares each case with the
 * baseline and exits by the comparison: 1 on a new finding. reproduce runs a
 * finding again with its case's prompt. The grammar is the command line's (ADR
 * 0046), and so are the exit codes: 0 passed, 1 violation, 2 invalid input, 3
 * incomplete.
 */

import { appendFileSync, existsSync, readdirSync, statSync } from "node:fs";
import { EOL } from "node:os";
import { join, resolve } from "node:path";

import { Help, UsageError, codePoints, head, manifestOf, parse, type Options } from "./arguments.js";
import { abortable, type Verdict } from "./engine.js";
import type { Exploration } from "./exploration.js";
import { EVIDENCE, Harness, MAX_MINUTES, worst } from "./harness.js";
import { ValidationError, label, utf8 } from "./model.js";
import { readExploration } from "./reader.js";
import { child, claim, exitCode, pathlib, reportSearchComparison, searchLines } from "./report.js";

/** The program name in usage and error lines. */
export const PROG = "perturb-host";

/** How many candidates a progress line reports at a time. */
const PROGRESS = 10;
/** The most a finding's definition holds, as the command line reads one. */
const DEFINITION_LIMIT = 65536;
/** A finding is named after its case: refund-finding-1 reproduces refund. */
const FINDING = /^(.+)-finding-[0-9]+$/s;

const COMMANDS = ["capabilities", "explore", "accept", "gate", "reproduce"];
/** The commands that search, which the first Ctrl+C stops instead of cancelling. */
const SEARCHES = ["explore", "accept", "gate"];

/** Where a host writes its text, such as a Node.js stream. */
export interface HostWriter {
  write(text: string): unknown;
}

export interface HostOptions {
  /** What --variant chooses from: labels, the first the default. */
  readonly variants: readonly string[];
  /** The arguments to read; the program's own by default. */
  readonly args?: readonly string[];
  /** Where results go; standard output by default. */
  readonly stdout?: HostWriter;
  /** Where progress and errors go; standard error by default. */
  readonly stderr?: HostWriter;
}

/** One command: the harness of its variant, what it was asked and where it writes. */
interface Job<E extends object, A extends object> {
  readonly harness: Harness<E, A>;
  readonly options: Options;
  readonly print: (text: string) => void;
  readonly complain: (text: string) => void;
  readonly stop: () => boolean;
  readonly signal: AbortSignal;
}

/**
 * Read options.args, build the harness of the chosen --variant with factory
 * and run the command; resolves to the exit code. The first Ctrl+C during a
 * search stops it at the next operation and keeps the evidence; the second, or
 * the first during another command, cancels.
 */
export async function runHost<E extends object, A extends object>(
  factory: (variant: string) => Harness<E, A> | Promise<Harness<E, A>>,
  options: HostOptions,
): Promise<number> {
  const { variants, args = process.argv.slice(2) } = options;
  if (!Array.isArray(variants) || variants.length === 0) {
    throw new ValidationError('Give the host\'s variants, such as ["main"]');
  }
  for (const variant of variants) label(variant);
  if (new Set(variants).size !== variants.length) throw new ValidationError("A variant is named twice");
  const print = writer(options.stdout, process.stdout);
  const complain = writer(options.stderr, process.stderr);
  const [command = "", ...rest] = args;
  // The parser whose usage error argparse would report.
  let prog = PROG;
  let parsed: Options;
  try {
    if (args.length === 0) throw new UsageError("the following arguments are required: command");
    if (command === "-h" || command === "--help") throw new Help();
    if (!COMMANDS.includes(command)) {
      throw new UsageError(`argument command: invalid choice: '${command}' (choose from ${COMMANDS.join(", ")})`);
    }
    prog = `${PROG} ${command}`;
    parsed = parse(`host ${command}`, rest, variants);
  } catch (error) {
    if (error instanceof Help) {
      print(usage(variants));
      return 0;
    }
    if (!(error instanceof UsageError)) throw error;
    // argparse reports arguments left over after every parser from the top-level one.
    const parser = error.message.startsWith("unrecognized arguments:") ? PROG : prog;
    complain(`${usage(variants)}\n${parser}: error: ${error.message}`);
    return 2;
  }
  const cancelling = new AbortController();
  const { signal } = cancelling;
  let stopping = false;
  const interrupt = (): void => {
    if (stopping || !SEARCHES.includes(command)) {
      cancelling.abort();
      return;
    }
    stopping = true;
    complain(`${PROG}: stopping at the next operation; press Ctrl+C again to cancel`);
  };
  process.on("SIGINT", interrupt);
  try {
    const harness = await abortable(Promise.resolve(factory(parsed.variant)), signal);
    if (!(harness instanceof Harness)) throw new ValidationError("The factory must return a harness from attach");
    if (command === "capabilities") {
      print(String(await harness.capabilities({ signal })));
      return 0;
    }
    if (harness.cases.size === 0) {
      throw new ValidationError("The harness states no case; state one with case(name, prompt)");
    }
    const stopFile = parsed.stopFile === null ? null : resolve(parsed.stopFile);
    const stop = (): boolean => stopping || (stopFile !== null && existsSync(stopFile));
    const job = { harness, options: parsed, print, complain, stop, signal };
    return await (command === "reproduce" ? reproduce(job) : search(job, command));
  } catch (error) {
    if (signal.aborted) {
      complain(`${PROG}: cancelled; no record written`);
      return 3;
    }
    const system = error instanceof Error && typeof (error as { code?: unknown }).code === "string";
    if (!(error instanceof ValidationError || system)) throw error;
    complain(`${PROG}: ${(error as Error).message}`);
    return 2;
  } finally {
    process.removeListener("SIGINT", interrupt);
  }
}

/** Writes lines to given as they are, or to the program's stream with the platform's line endings. */
function writer(given: HostWriter | undefined, standard: HostWriter): (text: string) => void {
  if (given !== undefined) return (text) => void given.write(`${text}\n`);
  return (text) => void standard.write(`${text}\n`.replaceAll("\n", EOL));
}

async function search<E extends object, A extends object>(job: Job<E, A>, command: string): Promise<number> {
  const { harness, options, print, complain, stop, signal } = job;
  const manifest = manifestOf(options.manifest);
  const cases = options.cases.length > 0 ? [...new Set(options.cases)] : [...harness.cases.keys()];
  const unstated = cases.find((name) => !harness.cases.has(name));
  if (unstated !== undefined) {
    throw new ValidationError(`The harness states no case '${unstated}'; its cases are ${stated(harness)}`);
  }
  const { resume } = options;
  if (resume !== null && cases.length !== 1) {
    throw new ValidationError("Resume needs exactly one selected case; pass one --case with --resume");
  }
  const minutes = options.minutes === null ? null : Number(options.minutes);
  if (minutes !== null && !(minutes >= 1 && minutes <= MAX_MINUTES)) {
    throw new ValidationError(`--minutes must be from 1 to ${MAX_MINUTES}`);
  }
  // accept and gate require a baseline; explore takes none.
  const baseline = pathlib(options.baseline ?? "");
  if (options.baseline !== null) checkBaseline(harness, baseline);
  const before = new Map<string, Exploration>();
  const out = pathlib(options.out ?? (command === "gate" ? "perturb-gate" : "perturb-explore"));
  if (command === "gate") {
    for (const name of cases) {
      const path = child(child(baseline, name), "explore.json");
      if (!isFile(path)) {
        throw new ValidationError(`The baseline ${baseline} has no search of case '${name}'; run accept first`);
      }
      before.set(name, readExploration(path));
    }
    for (const name of cases) {
      claim(child(child(out, "search"), name), "exploration");
      claim(child(child(out, "changes"), name), "comparison");
    }
  } else if (command === "explore") {
    for (const name of cases) claim(child(out, name), "exploration");
  }
  const started = performance.now();
  const progress = (name: string, ran: number): void => {
    if (ran % PROGRESS !== 0) return;
    const passed = (performance.now() - started) / 60_000;
    const left = minutes === null ? "" : `, ${Math.max(0, minutes - passed).toFixed(1)} minutes left`;
    complain(`${PROG}: ${name}: ${ran} candidates${left}`);
  };
  const found = await harness.explore(null, {
    ...(options.budget === null ? {} : { budget: Number(options.budget) }),
    ...(options.work === null ? {} : { work: Number(options.work) }),
    ...(options.depth === null ? {} : { depth: Number(options.depth) }),
    ...(options.parallel === null ? {} : { parallel: Number(options.parallel) }),
    ...(resume === null ? {} : { resume }),
    ...(minutes === null ? {} : { minutes }),
    variant: options.variant,
    cases,
    stop,
    manifest,
    progress,
    signal,
  });
  if (command === "explore") {
    found.write(out);
    print(found.summary());
    print(out);
    return exitCode(found);
  }
  if (command === "accept") {
    if (!found.complete) {
      print(found.summary());
      print(`Not accepted: the search is not complete, so nothing was written to ${baseline}.`);
      // A control that failed is a violation; anything else left it short.
      return exitCode({ verdict: found.control === "violation" ? "violation" : "incomplete" });
    }
    found.write(baseline);
    print(found.summary());
    print(`Accepted: ${baseline}`);
    return 0;
  }
  found.write(child(out, "search"));
  const changes = child(out, "changes");
  const verdicts: Verdict[] = [];
  const lines: string[] = [];
  for (const [name, earlier] of before) {
    const after = found.cases.get(name)?.exploration as Exploration;
    const change = reportSearchComparison(earlier, after, child(changes, name));
    verdicts.push(change.verdict);
    lines.push(...searchLines(change));
  }
  const verdict = worst(verdicts);
  for (const line of lines) print(line);
  print(changes);
  publishSummary(harness.name, options.variant, verdict, lines);
  return exitCode({ verdict });
}

/**
 * A baseline holds one folder per case and no evidence of its own; a folder of
 * a case the harness no longer states is refused, not ignored.
 */
function checkBaseline<E extends object, A extends object>(harness: Harness<E, A>, baseline: string): void {
  const evidence = EVIDENCE.find((name) => existsSync(child(baseline, name)));
  if (evidence !== undefined) {
    throw new ValidationError(`${baseline} holds ${evidence}; a baseline holds one folder per case`);
  }
  if (statSync(baseline, { throwIfNoEntry: false })?.isDirectory() !== true) return;
  for (const name of readdirSync(baseline).sort(codePoints)) {
    if (isFile(join(baseline, name, "explore.json")) && !harness.cases.has(name)) {
      throw new ValidationError(
        `The baseline holds case '${name}', which the harness does not state; remove its folder`,
      );
    }
  }
}

/** Add the gate's lines to the job summary of a GitHub Actions step. */
function publishSummary(name: string, variant: string, verdict: Verdict, lines: readonly string[]): void {
  const target = process.env["GITHUB_STEP_SUMMARY"];
  if (target === undefined || target === "") return;
  const text = [`## Perturb gate: ${name} ${variant}: ${verdict}`, "", "```text", ...lines, "```", "", ""];
  appendFileSync(target, text.join("\n"));
}

async function reproduce<E extends object, A extends object>(job: Job<E, A>): Promise<number> {
  const { harness, options, print, signal } = job;
  const path = pathlib(options.path);
  const data = head(path, DEFINITION_LIMIT + 1);
  if (data.length > DEFINITION_LIMIT) {
    throw new ValidationError(`${path} exceeds ${DEFINITION_LIMIT / 1024} KiB`);
  }
  let name: unknown = null;
  try {
    name = (JSON.parse(utf8(data)) as { readonly name?: unknown } | null)?.name;
  } catch {
    // What is not JSON names no case.
  }
  if (typeof name === "string" && !harness.cases.has(name)) name = FINDING.exec(name)?.[1];
  const prompt = typeof name === "string" ? harness.cases.get(name) : undefined;
  if (prompt === undefined) {
    throw new ValidationError(`${path} names no case of this harness; its cases are ${stated(harness)}`);
  }
  const out = pathlib(options.out ?? "perturb-out");
  claim(out, "report");
  const result = await harness.reproduce(path, prompt, { variant: options.variant, signal });
  result.write(out);
  print(result.summary());
  print(out);
  return exitCode(result);
}

/** The names of a harness's cases, as an error lists them. */
function stated<E extends object, A extends object>(harness: Harness<E, A>): string {
  return [...harness.cases.keys()].join(", ");
}

function isFile(path: string): boolean {
  return statSync(path, { throwIfNoEntry: false })?.isFile() === true;
}

/** The commands and their options, as the Python host's parsers state them. */
function usage(variants: readonly string[]): string {
  return `usage: ${PROG} [-h] {${COMMANDS.join(",")}} ...

Explore, accept, gate and reproduce the cases of an attached agent's harness.
Options go before or after the path, as --name value or --name=value; -h or
--help after any command prints this text.

  capabilities           print the tools and the faults that can reach them
  explore                search every case, or the --case ones, and write one
      [--out DIR]        folder each (default perturb-explore)
  accept --baseline DIR  search and write the complete search as the baseline
  gate --baseline DIR    search, compare each case with the baseline, exit 1 on
      [--out DIR]        a new finding (default perturb-gate)
  reproduce PATH         run a finding's definition again with its case's prompt
      [--out DIR]        (default perturb-out)

  every command: [--variant {${variants.join(",")}}]
  explore, accept, gate: [--case NAME] (repeatable) [--depth N] [--budget N] [--work N]
      [--parallel N] [--minutes M] [--stop-file PATH] [--manifest KEY=VALUE]
  explore, accept: [--resume PATH] with exactly one case

Exit codes: 0 passed, 1 a rule was violated or the gate found a new finding, 2
invalid input, 3 evidence incomplete.`;
}
