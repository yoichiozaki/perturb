#!/usr/bin/env node
/**
 * The perturb command line of the TypeScript SDK: semantic, init, validate,
 * run, replay, report, compare, pool, explore, verify-search, compare-search
 * and campaign commands, distill and migrate, with the output and exit codes of the Python and .NET
 * command lines (0 passed, 1 a check was violated, 2 invalid input, 3 evidence
 * incomplete).
 */

import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { EOL } from "node:os";
import { basename, dirname, join, resolve } from "node:path";

import { Help, UsageError, codePoints, head, manifestOf, parse } from "./arguments.js";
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
  decode,
  integer,
  isObject,
  utf8,
  SDK_VERSION,
  SLOTS,
  VERSION,
  type Domain,
  type Fault,
  type Phase,
} from "./model.js";
import { DECIDED } from "./obligations.js";
import { distill, planCampaign, readCampaignResult, readExploration, readRecord, verifyCampaign } from "./reader.js";
import {
  MAX_POOL,
  campaignComparisonJson,
  child,
  claim,
  claimCampaign,
  comparison,
  comparisonJson,
  explain,
  exitCode,
  isSemantic,
  named,
  pathlib,
  pool,
  pythonJson,
  report,
  reportCampaign,
  reportCampaignComparison,
  reportExploration,
  reportPool,
  reportSearchComparison,
  reportSemantic,
  replaceFile,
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
      [--agent {plain,openai,openai-agents,ai-sdk,langgraph}]
                         or a toy agent on this framework and the host that
                         explores, accepts, gates and reproduces it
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
      [--variant {fixed,broken}] [--depth N] [--budget N] [--work N] [--parallel N]
      [--resume PATH] [--out DIR]
      [--stop-file PATH] [--manifest KEY=VALUE] that violate it
      [--alone OP]       try faults on OP only by themselves
      [--sarif]
  verify-search PATH     verify a perturb.dev/v3 or v2 explore.json and print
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
                         perturb.dev/v3 and print each change that can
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

/**
 * Write a toy agent on agent's framework and the host that explores, accepts,
 * gates and reproduces it, refusing before writing either if one exists (ADR
 * 0057). Both are .mts files: Node.js runs them as they are, as ES modules
 * whatever the folder's package.json says.
 */
function scaffold(agent: string): number {
  const files = [
    ["toy-agent.mts", `${agent}.mts.tmpl`],
    ["perturb-host.mts", "perturb-host.mts.tmpl"],
  ] as const;
  for (const [name] of files) {
    if (existsSync(name)) throw new ValidationError(`${name} exists; run init --agent in another folder`);
  }
  for (const [name, template] of files) {
    writeFileSync(name, readFileSync(new URL(`./scaffold/${template}`, import.meta.url)), { flag: "wx" });
    print(`Created ${name}`);
  }
  print("Next: node perturb-host.mts explore");
  return 0;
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
        : found.halt === "work"
          ? "; the proposal budget ended the search"
          : found.stoppedAt !== null
            ? "; a stop interrupted the proposal count"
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

/** A semantic run or search in a few lines: its verdict, then each case's rows, facts and decisions. */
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

/** Print what each row of a verified perturb.dev/v2 run or search decided. */
function semantics(result: SemanticRun | SemanticSearch): number {
  print(semanticLines(result).join("\n"));
  return exitCode(result);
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
      if (args.agent !== null) return scaffold(args.agent);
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
        ...(args.work !== null ? { work: Number(args.work) } : {}),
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
      if (isSemantic(args.path, "explore.json")) {
        return semantics(SemanticSearch.parse(head(args.path, 2 * SEMANTIC_LIMIT + 65537)));
      }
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
            replaceFile(temporary, target);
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
        print(`Valid: ${path}${legacy ? ` (legacy ${LEGACY}; runs record ${VERSION})` : ""}`);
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
      else if (isSemantic(args.path, "run.json")) {
        return semantics(SemanticRun.parse(head(args.path, SEMANTIC_LIMIT + 1)));
      }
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
