/**
 * Attach Perturb to an existing agent (ADR 0037, ADR 0056, ADR 0087), as
 * python/perturb/harness.py attaches it.
 *
 * A harness builds a fresh environment and a fresh agent for every arm, wires
 * the agent's tools and model through the session, runs one request, and
 * measures the business rules on the environment, never on the agent's answer.
 * Everything it runs goes through run and explore with a perturb.dev/v3
 * definition: a rule is a metric and a built-in check, a goal is a check that
 * only controls must satisfy, and a finding is an ordinary definition that the
 * harness can run again. Every reader recomputes each verdict from the record,
 * without the host. Its reports are worded as Python's and C#'s, so the three
 * print the same text for the same search.
 */

import { existsSync } from "node:fs";
import { isDeepStrictEqual } from "node:util";

import {
  ExperimentStopped,
  Injected,
  Port,
  abortable,
  callsMade,
  cause,
  run as execute,
  thrown,
  type Event,
  type Evaluator,
  type Intervention,
  type Run,
  type Scenario,
  type Session,
  type Trial,
  type Verdict,
} from "./engine.js";
import {
  MAX_BUDGET,
  MAX_DEPTH,
  MAX_PARALLEL,
  MAX_WORK,
  bounded,
  exploreVerified as search,
  type Exploration,
} from "./exploration.js";
import {
  Check,
  Experiment,
  Fault,
  V3,
  ValidationError,
  boundedRead,
  checkManifest,
  decode,
  fingerprint,
  has,
  label,
  utf8,
  type Capability,
} from "./model.js";
import { readExploration } from "./reader.js";
import { child, claim, pathlib, report, reportExploration } from "./report.js";

/** The largest metric a record holds. */
const MAX_METRIC = 1_000_000;
/** The longest time budget of a search, a day, in minutes. */
export const MAX_MINUTES = 1440;
/** A rule's id is a metric name; a goal of a perturb.dev/v1 finding, judged as saved, was an evaluator that adds "goal." to it. */
const ID_LENGTH = 48;
const GOAL = "goal.";
/** What a reproduction's replaced reads return; a stale fixture shapes it. */
const STALE = "stale";
const NOTE = "agent_error";
/** The mark of a request that got an answer, and the rule that requires it. */
const ANSWERED = "answered";
const ANSWER = "The request gets an answer";
/** How many of a failing control's last steps a summary shows. */
const LAST_STEPS = 8;
/** The files that make a folder the evidence of one run or search. */
export const EVIDENCE: readonly string[] = ["run.json", "pool.json", "explore.json", "campaign.json"];
/**
 * The manifest entries that bind a search to what it ran: the fingerprints of
 * the workload the host states and of the prompt. Only the harness writes them.
 */
const WORKLOAD = "harness.workload";
const PROMPT = "harness.prompt";
const LABEL = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/;
/** Names Windows keeps for devices, with or without an extension: no folder of a case can have one. */
const DEVICE = /^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$/i;

/**
 * The harness was used in a way that cannot give evidence, such as an agent
 * built once and reused across arms, a tool left unwired or a rule that
 * measured a value it cannot judge. The arm ends as Infrastructure Error;
 * summaries print this message, which never holds the agent's data.
 */
export class HarnessError extends ValidationError {
  override name = "HarnessError";
}

/** Refuse an option no one reads, as Python and C# refuse an argument they do not know. */
function only(options: object, where: string, names: readonly string[]): void {
  const unknown = Object.keys(options).find((name) => !names.includes(name));
  if (unknown !== undefined) throw new TypeError(`${where} takes no option '${unknown}'`);
}

/** A tool the agent offers its model, as its framework describes it. */
export interface Tool {
  readonly name: string;
  readonly description?: string;
  /** The JSON schema of its arguments. */
  readonly parameters?: unknown;
  /** Structured metadata, such as MCP's readOnlyHint; absent when the framework states nothing. */
  readonly readOnly?: boolean;
  /** The sub-agent whose calls it is; absent for the harness's own agent. */
  readonly agent?: string;
}

/**
 * A business rule measured on the environment. An invariant must hold in
 * every arm; a goal must hold in every control, so an agent that does nothing
 * cannot pass, and is not judged under a fault.
 */
export class Rule<E = never> {
  constructor(
    readonly id: string,
    readonly text: string,
    readonly goal: boolean,
    readonly atMost: number | null,
    readonly atLeast: number | null,
    readonly measure: (environment: E) => unknown,
  ) {}

  /**
   * The id a rule gets from its text: its ASCII words in lower case, joined by
   * hyphens, at most 48 characters. Any other character separates words, even
   * one whose lower case is ASCII, such as the Kelvin sign; the three SDKs
   * compute it alike.
   */
  static slug(text: string): string {
    let slug = "";
    for (const word of text.match(/[A-Za-z0-9]+/g) ?? []) {
      const longer = slug === "" ? word.toLowerCase() : `${slug}-${word.toLowerCase()}`;
      if (longer.length > ID_LENGTH) break;
      slug = longer;
    }
    if (slug === "") throw new ValidationError(`Give the rule '${text}' an id: its text has no ASCII words`);
    return /^[a-z]/.test(slug) ? slug : `rule-${slug}`.slice(0, ID_LENGTH);
  }

  get counted(): boolean {
    return this.atMost !== null || this.atLeast !== null;
  }

  get expected(): string {
    if (this.atMost !== null && this.atLeast !== null) return `from ${this.atLeast} to ${this.atMost}`;
    if (this.atMost !== null) return `at most ${this.atMost}`;
    if (this.atLeast !== null) return `at least ${this.atLeast}`;
    return "holds";
  }

  actual(value: number | null): string {
    if (value === null) return "not measured";
    return this.counted ? String(value) : value === 1 ? "holds" : "broken";
  }

  holds(value: number): boolean {
    if (!this.counted) return value === 1;
    return (this.atLeast === null || value >= this.atLeast) && (this.atMost === null || value <= this.atMost);
  }

  /** @internal The checks a definition judges the rule by; a goal's judge only controls (ADR 0053). */
  checks(): Check[] {
    const bound = (kind: "min" | "max", limit: number): Check =>
      Check.parse({ kind, metric: this.id, limit, ...(this.goal ? { arm: "control" } : {}) });
    if (!this.counted) return [bound("min", 1)];
    return [
      ...(this.atLeast !== null ? [bound("min", this.atLeast)] : []),
      ...(this.atMost !== null ? [bound("max", this.atMost)] : []),
    ];
  }

  /** @internal The metric a measured value records, or null when the measure could not tell. */
  metric(value: unknown): number | null {
    if (value === null || value === undefined) return null;
    if (!this.counted) {
      if (typeof value !== "boolean") {
        throw new HarnessError(
          `Rule '${this.text}' must return true, false or null, not ${typeof value}; ` +
            "give atMost or atLeast to bound a count",
        );
      }
      return Number(value);
    }
    if (typeof value !== "number" || !Number.isInteger(value)) {
      throw new HarnessError(`Rule '${this.text}' must measure an integer or null, not ${described(value)}`);
    }
    if (value < 0 || value > MAX_METRIC) {
      throw new HarnessError(
        `Rule '${this.text}' must measure an integer from 0 to ${MAX_METRIC}, not ${value}; ` +
          "state a sign as a predicate instead",
      );
    }
    return value === 0 ? 0 : value;
  }
}

/** A value that is no count: a number that is no integer as itself, and anything else by its type alone. */
function described(value: unknown): string {
  return typeof value === "number" ? String(value) : typeof value;
}

/**
 * How the harness registered a tool: as a read, a write (with a commit probe)
 * or an opaque call, and why: declared by the host, stated by the framework's
 * metadata, or unknown.
 */
export interface Classified {
  readonly tool: Tool;
  readonly capability: Capability;
  readonly source: "declared" | "metadata" | "unknown";
}

/** What the harness can test on this agent, and what it cannot. */
export class Capabilities {
  constructor(
    readonly name: string,
    readonly framework: string,
    readonly tools: readonly Classified[],
    readonly seams: readonly string[],
    readonly stale: readonly string[],
    readonly goals: number,
    readonly invariants: number,
    /**
     * Whether the adapter runs the tool calls of one model answer through
     * Port.member, so a search can reorder them (ADR 0067).
     */
    readonly gathers = false,
  ) {}

  /** The registered operations: every tool, then every seam as a call. */
  get operations(): ReadonlyMap<string, Capability> {
    return new Map<string, Capability>([
      ...this.tools.map((c) => [c.tool.name, c.capability] as const),
      ...this.seams.map((seam) => [seam, "call"] as const),
    ]);
  }

  /** Each fault family and whether it can reach this agent. */
  get faults(): readonly (readonly [string, string])[] {
    const writes = this.tools.filter((c) => c.capability === "write").map((c) => c.tool.name);
    const reads = this.tools.some((c) => c.capability === "read");
    const tools = this.tools.length > 0 ? "supported" : "no tools";
    const model = this.seams.includes("model");
    const unwired = "model not wired through Perturb";
    return [
      ["Tool failure (fail)", tools],
      ["Tool timeout (timeout)", tools],
      [
        "Lost reply after a commit (response_loss)",
        writes.length > 0 ? `supported on ${writes.join(", ")}` : "needs a write tool with a commit probe",
      ],
      [
        "Stale read (replace)",
        this.stale.length > 0
          ? `supported on ${this.stale.join(", ")}`
          : reads
            ? "needs a stale fixture"
            : "needs a read tool and a stale fixture",
      ],
      [
        "Model errors (fail as 500, timeout, unauthorized 401, forbidden 403; rate_limit 429 on request)",
        model ? "supported" : unwired,
      ],
      [
        "Model responses (cut, truncate, malformed_arguments, content_filter, prompt_filter, unknown_tool, " +
          "wrong_type_arguments, repeated_call, refusal, stream_error)",
        model ? "supported on Chat Completions and Responses" : unwired,
      ],
      [
        "Reordered parallel tool calls (defer)",
        this.tools.length === 0
          ? "no tools"
          : this.gathers
            ? "supported when the framework runs an answer's tool calls at once"
            : "unordered: the adapter does not group an answer's tool calls",
      ],
    ];
  }

  /** What cannot be tested, and how to close each gap. */
  get gaps(): readonly string[] {
    const gaps: string[] = [];
    for (const { tool, capability, source } of this.tools) {
      if (capability === "call" && source === "unknown") {
        gaps.push(
          `${tool.name}: side effects unknown, so a lost reply after a commit and a stale read are not explored; ` +
            "declare it in reads or give it a commit probe",
        );
      } else if (capability === "call" && tool.readOnly === false) {
        gaps.push(
          `${tool.name}: its framework says it may write, but it has no commit probe, so a lost reply after a ` +
            "commit is not explored",
        );
      }
    }
    if (!this.seams.includes("model")) gaps.push("the model is not wired through Perturb: no model fault runs");
    if (this.goals === 0) {
      gaps.push("no goal: an agent that does nothing passes every invariant; add a goal that a control must reach");
    }
    if (this.invariants === 0) gaps.push("no invariant: no rule is checked under a fault");
    return gaps;
  }

  toString(): string {
    const width = this.tools.length > 0 ? Math.max(...this.tools.map((c) => c.tool.name.length)) : 4;
    const lines = [`Agent: ${this.name}`, "", `Framework: ${this.framework}`, "", "Tools:"];
    for (const { tool, capability, source } of this.tools) {
      const evidence =
        capability === "write"
          ? "commit probe"
          : capability === "read" && this.stale.includes(tool.name)
            ? "stale fixture"
            : "";
      const row =
        `  ${tool.name.padEnd(width)}  ${capability.padEnd(5)}  ${source.padEnd(8)}  ${evidence}`.trimEnd();
      lines.push(tool.agent !== undefined ? `${row}  by ${tool.agent}` : row);
    }
    if (this.tools.length === 0) lines.push("  none found");
    lines.push("", `Seams: ${this.seams.join(", ") || "none"}`, "", "Faults:");
    lines.push(...this.faults.map(([fault, status]) => `  ${fault}: ${status}`));
    lines.push("", "Gaps:");
    lines.push(...(this.gaps.length > 0 ? this.gaps.map((gap) => `  ${gap}`) : ["  none"]));
    return lines.join("\n");
  }
}

/** Reads the version of the system of record, such as a ledger's length, from an arm's environment. */
export type CommitProbe<E> = (environment: E) => unknown;
/** The stale answer a replaced read returns, in the tool's own shape, from the call's arguments. */
export type StaleFixture<E> = (environment: E, args: unknown) => unknown;

/** @internal A tool call that an answer of the model asks for: its id, if any, and the JSON text of its arguments. */
export interface AnsweredCall {
  readonly id: string | null;
  readonly name: string;
  readonly arguments: string;
}

interface Placed extends AnsweredCall {
  readonly turn: number;
  readonly index: number;
  readonly count: number;
}

/** What the record of a write showed when an answer asked for the write, and how much the arm had recorded then. */
interface Asked {
  readonly value: unknown;
  readonly recorded: number;
}

/**
 * @internal The calls of an arm's model answers that wireTools runs, each with
 * its place among those of its answer until it runs (ADR 0067). wireModel reads
 * the answers.
 */
export class Answers {
  /** Whether wireModel reads the answers of the agent's model. */
  read = false;
  /** The tools that wireTools runs, by the names the model calls them by. */
  readonly routed = new Set<string>();
  private readonly waiting: Placed[] = [];
  private readonly asked = new Map<string, Asked>();
  private readonly port: Port | null;
  private turn = -1;

  constructor(
    private readonly session: Session | null,
    private readonly probes: Readonly<Record<string, () => unknown>>,
  ) {
    this.port = session === null ? null : new Port(session);
  }

  /** Give each call of one answer its place, in the order the model wrote them, before the agent gets the answer. */
  async place(calls: readonly AnsweredCall[]): Promise<void> {
    const routed = calls.filter((call) => this.routed.has(call.name));
    if (routed.length === 0) return;
    this.turn += 1;
    routed.forEach((call, index) => this.waiting.push({ ...call, turn: this.turn, index, count: routed.length }));
    for (const name of new Set(routed.map((call) => call.name))) {
      this.asked.delete(name);
      const recorded = this.session?.recorded() ?? 0;
      const value = this.quiet(recorded) ? await this.probed(name) : null;
      if (value !== null && this.quiet(recorded)) this.asked.set(name, { ...value, recorded });
    }
  }

  /** Whether the arm recorded no more than so many events, and runs nothing that may explain a change. */
  private quiet(recorded: number): boolean {
    return this.session?.recorded() === recorded && !this.session.busy();
  }

  /**
   * End the arm when a write ran outside Perturb. JavaScript shows no call of a
   * function that the agent holds unwired, but the write's record then changes
   * after an answer asked for it, while the arm recorded nothing that could
   * explain the change. wireModel checks before each request, and the harness
   * when the agent's work ends.
   */
  async check(): Promise<void> {
    for (const [name, { value, recorded }] of this.asked) {
      const now = this.quiet(recorded) ? await this.probed(name) : null;
      if (now === null || !this.quiet(recorded)) {
        this.asked.delete(name);
      } else if (!isDeepStrictEqual(now.value, value)) {
        throw this.port?.defect(
          new HarnessError(
            `The record of '${name}' changed after the model asked for it, but nothing ran through Perturb since, so ` +
              "the write ran outside; build the agent on the tools that wireTools returned",
          ),
        );
      }
    }
  }

  /** What a write's probe reads, or null for a tool without one. A probe that fails is reported by the write itself. */
  private async probed(name: string): Promise<{ readonly value: unknown } | null> {
    const probe = Object.hasOwn(this.probes, name) ? this.probes[name] : undefined;
    if (probe === undefined) return null;
    try {
      return { value: await probe() };
    } catch {
      return null;
    }
  }

  /**
   * Run work, a call of a tool, as a member of one gather with the calls of its
   * answer that run at once. The call is the one with its id, or, when its
   * framework passes none, the first that asks for the tool with this input in
   * the latest answer that does. Any other call runs as an ordinary one.
   */
  run<T>(
    tool: string,
    id: string | null,
    input: unknown,
    work: () => Promise<T>,
    signal: AbortSignal | null,
  ): Promise<T> {
    const asked = (call: Placed): boolean => (id !== null ? call.id === id : call.name === tool && states(call, input));
    const turn = this.waiting.findLast(asked)?.turn;
    const at = this.waiting.findIndex((call) => call.turn === turn && asked(call));
    const [call] = at < 0 ? [] : this.waiting.splice(at, 1);
    if (call === undefined || this.port === null) return work();
    return this.port.member(call.turn, call.index, call.count, work, { signal });
  }
}

/** Whether input is a call's arguments, parsed or as the text the model wrote. */
function states(call: AnsweredCall, input: unknown): boolean {
  if (input === call.arguments) return true;
  try {
    return isDeepStrictEqual(JSON.parse(call.arguments), input);
  } catch {
    return false;
  }
}

/**
 * What one arm's agent factory receives: the arm's environment and the seams
 * through which Perturb reaches the agent's dependencies. While the harness
 * discovers the agent, discovering is true, there is no session, and the seams
 * pass everything through unchanged.
 */
export class Wiring<E extends object> {
  /** @internal */
  readonly offered: Tool[] = [];
  /** @internal */
  readonly seams = new Map<string, Readonly<Record<string, Intervention>>>();
  /** @internal */
  readonly answers: Answers;
  /** @internal What to undo when the agent's work in the arm ends. */
  readonly undo: (() => void)[] = [];
  private grouped = false;

  /** @internal */
  constructor(
    /** The agent name every operation of this harness is recorded under. */
    readonly agent: string,
    readonly environment: E,
    private readonly arm: Session | null,
    private readonly commits: ReadonlyMap<string, CommitProbe<E>>,
    private readonly stale: ReadonlyMap<string, StaleFixture<E>>,
  ) {
    this.answers = new Answers(arm, this.probes());
  }

  /** @internal Whether an answer's calls are grouped: an adapter said so, or both the model and the tools are wired. */
  get gathers(): boolean {
    return this.grouped || (this.answers.read && this.answers.routed.size > 0);
  }

  get discovering(): boolean {
    return this.arm === null;
  }

  /**
   * Whether this arm can fault an operation: false only while the harness
   * discovers the agent. An adapter wraps a seam only when it is faulted and
   * otherwise passes the dependency through.
   */
  faulted(operation: string): boolean {
    void operation;
    return this.arm !== null;
  }

  get session(): Session {
    if (this.arm === null) {
      throw new ValidationError(
        "There is no session while Perturb discovers the agent; check wiring.discovering first",
      );
    }
    return this.arm;
  }

  /**
   * Report the tools the agent offers its model. Framework adapters call it; a
   * tool that is not offered is not registered, so calling it ends the arm as
   * Infrastructure Error.
   */
  offer(tools: Iterable<Tool>): void {
    this.offered.push(...tools);
  }

  /**
   * Report that the adapter runs the tool calls of one model answer through
   * Port.member, so the calls a framework runs at once are one gather whose
   * order a search can change (ADR 0067).
   */
  gather(): void {
    this.grouped = true;
  }

  /**
   * Declare a call operation that an adapter observes, such as the model, with
   * the custom fault kinds the adapter handles.
   */
  seam(operation: string, interventions: Readonly<Record<string, Intervention>> = {}): void {
    this.seams.set(label(operation), { ...interventions });
  }

  /** The commit probes of the write tools, bound to this arm's environment. */
  probes(): Record<string, () => unknown> {
    return Object.fromEntries([...this.commits].map(([name, probe]) => [name, () => probe(this.environment)]));
  }

  /**
   * The stale fixtures of the read tools, bound to this arm's environment: the
   * answer a replaced read returns, in the tool's own shape.
   */
  fixtures(): Record<string, (label: string, args: unknown) => unknown> {
    return Object.fromEntries(
      [...this.stale].map(([name, stale]) => [name, (_label: string, args: unknown) => stale(this.environment, args)]),
    );
  }
}

/** Builds the agent, as production builds it, on an arm's fresh environment. */
export type AgentFactory<E extends object, A extends object> = (environment: E, wiring: Wiring<E>) => A | Promise<A>;

/** A rule an arm broke: its text, what it expected and what the environment showed. */
export interface Violation {
  readonly rule: string;
  readonly expected: string;
  readonly actual: string;
}

/**
 * A minimal fault set that broke a rule, with what happened and a definition
 * that reproduces it. hints are where to look, not facts.
 */
export class Finding {
  constructor(
    readonly number: number,
    readonly faults: readonly Fault[],
    readonly violations: readonly Violation[],
    readonly failed: number,
    readonly treatments: number,
    readonly steps: readonly string[],
    readonly hints: readonly string[],
    readonly definition: Experiment,
    /** The injected fault escaped the agent: nothing handled it. */
    readonly unhandled = false,
  ) {}

  /** The faults; one of another agent than the one the definition tests names it. */
  get trigger(): string {
    return this.faults.map((fault) => triggered(fault, this.definition.target)).join("; ");
  }
}

/**
 * Findings that break the same rules after a fault at the same operation,
 * simplest first; unhandled groups the faults that escaped the agent. They may
 * still have different causes.
 */
export class FindingGroup {
  constructor(
    readonly rules: readonly string[],
    readonly operation: string,
    readonly findings: readonly Finding[],
    readonly unhandled = false,
  ) {}

  get title(): string {
    const broke = this.rules.join("; ");
    if (!this.unhandled) return `${broke}, after a fault on ${this.operation}`;
    const escaped = `A fault on ${this.operation} escaped the agent`;
    return broke === "" ? escaped : `${escaped}, and it broke: ${broke}`;
  }
}

/** The outcome of a run or a reproduction, with the rules it broke. */
export class HarnessResult {
  private readonly rules: readonly Rule[];

  /** @internal */
  constructor(
    private readonly name: string,
    rules: readonly Rule[],
    readonly run: Run,
  ) {
    this.rules = [...rules];
  }

  get verdict(): Verdict {
    return this.run.verdict;
  }

  get passed(): boolean {
    return this.run.passed;
  }

  /** Each failed arm with the rules it broke. */
  get violations(): readonly (readonly [Trial, readonly Violation[]])[] {
    return this.run.results
      .filter((row) => row.outcome === "Failed")
      .map((row) => [row, violationsOf(row, this.run.design, this.rules)] as const);
  }

  summary(): string {
    const lines = [`${this.name} ${this.run.variant}: ${this.verdict}`];
    for (const row of this.run.results) {
      if (row.outcome === "Passed") continue;
      lines.push(`  trial ${row.trial} ${row.arm}: ${row.outcome}`);
      lines.push(...broke(violationsOf(row, this.run.design, this.rules)));
      if (row.outcome === "Failed" && row.arm === "treatment") {
        lines.push(...stepsOf(row, this.name).map((step, n) => `    ${n + 1}. ${step}`));
      }
      if (telling(row)) lines.push(`    issues: ${row.issues.join(", ")}`);
      if (row.error !== undefined) lines.push(`    error: ${errorText(row.error)}`);
    }
    return lines.join("\n");
  }

  assertPassed(): void {
    if (!this.passed) throw new Error(this.summary());
  }

  /** Write run.json, report.html, junit.xml and stats.json; returns the folder. */
  write(directory: string): string {
    const folder = pathlib(directory);
    report(this.run, folder);
    return folder;
  }
}

/**
 * The outcome of exploring one request, or every case of a harness: its
 * findings, each with the rule it broke, the trigger, what happened and how to
 * reproduce it.
 *
 * A search of one request holds its core exploration: one complete
 * perturb.dev/v3 search with one control, one budget and one boundary,
 * which tries the seams' faults only alone and combines the tools'. A search
 * of the harness's cases holds one such search per case in cases, in the order
 * they were stated, and no exploration of its own; its findings and groups are
 * theirs, in that order, each numbered within its case.
 */
export class Search {
  /** The core search of one request, or null for a search of cases. */
  readonly exploration: Exploration | null;
  /** The search of each case, by name in the order they were stated; empty for one request. */
  readonly cases: ReadonlyMap<string, Search>;
  /** The case this search belongs to, or null. */
  readonly case: string | null;
  readonly findings: readonly Finding[];
  readonly groups: readonly FindingGroup[];
  private readonly rules: readonly Rule[];
  private written: string | null = null;

  /** @internal */
  constructor(
    private readonly name: string,
    rules: readonly Rule[],
    found: Exploration | ReadonlyMap<string, Search>,
    of: string | null = null,
    /** Whether the caller's stop or time budget held when the search ended. */
    private readonly stopped = false,
  ) {
    this.rules = [...rules];
    this.case = of;
    if (found instanceof Map) {
      if (found.size === 0) throw new ValidationError("A search has an exploration or cases");
      this.exploration = null;
      this.cases = new Map(found as ReadonlyMap<string, Search>);
      this.findings = [...this.cases.values()].flatMap((s) => s.findings);
      this.groups = [...this.cases.values()].flatMap((s) => s.groups);
      return;
    }
    const e = found as Exploration;
    this.exploration = e;
    this.cases = new Map();
    const definitions = e.findings;
    this.findings = e.candidates
      .filter((c) => c.verdict === "violation")
      .map((candidate, n) => {
        const treatment = candidate.evidence.find((r) => r.arm === "treatment");
        const row = candidate.evidence.find((r) => r.outcome === "Failed") ?? treatment;
        const { failed, passed, missed } = candidate.treatments;
        return new Finding(
          n + 1,
          candidate.faults,
          row === undefined ? [] : violationsOf(row, e.design, this.rules),
          failed,
          failed + passed + missed,
          treatment === undefined ? [] : stepsOf(treatment, name),
          hintsOf(candidate.faults),
          definitions[n] as Experiment,
          row !== undefined && row.issues.includes("unhandled"),
        );
      });
    const grouped = new Map<string, Finding[]>();
    for (const f of this.findings) {
      // An arm that a fault escaped states no broken rule (R-OUT-6), so its
      // findings never share a key with those of a fault the agent handled.
      const key = JSON.stringify([rulesOf(f), (f.faults.at(-1) as Fault).operation]);
      grouped.set(key, [...(grouped.get(key) ?? []), f]);
    }
    this.groups = [...grouped.values()].map((members) => {
      const first = members[0] as Finding;
      return new FindingGroup(
        rulesOf(first),
        (first.faults.at(-1) as Fault).operation,
        members.sort((a, b) => a.faults.length - b.faults.length || a.number - b.number),
        first.unhandled,
      );
    });
  }

  /** How the agent did without faults: every case's control must pass. */
  get control(): Verdict {
    return this.exploration?.control ?? worst([...this.cases.values()].map((s) => s.control));
  }

  /** Whether every search ran every candidate it proposed. */
  get complete(): boolean {
    return this.exploration?.complete ?? [...this.cases.values()].every((s) => s.complete);
  }

  get verdict(): Verdict {
    if (this.exploration === null) return worst([...this.cases.values()].map((s) => s.verdict));
    return this.control !== "passed" ? this.control : this.exploration.verdict;
  }

  get passed(): boolean {
    return this.verdict === "passed";
  }

  /** Where a finding's definition is, or will be once the search is written. */
  private where(finding: Finding | null): string {
    const file = finding === null ? "finding-N.json" : `finding-${finding.number}.json`;
    if (this.written === null) return `${this.case === null ? file : `${this.case}/${file}`} (call write())`;
    return finding === null ? this.written : child(this.written, file);
  }

  summary(): string {
    const e = this.exploration;
    if (e === null) {
      const searches = [...this.cases.values()];
      const variant = ((searches[0] as Search).exploration as Exploration).variant;
      return [
        `Perturb explored ${counted(searches.length, "case")} of ${this.name} (${variant}): ${this.verdict}.`,
        ...searches.flatMap((s) => ["", s.summary()]),
      ].join("\n");
    }
    const subject = this.case === null ? this.name : `${this.name}, case ${this.case}`;
    if (this.control !== "passed") {
      const failed = failedControl(e);
      if (this.stopped && failed?.issues.length === 1 && failed.issues[0] === "aborted") {
        // A stop or a time budget, not the agent, ended the control.
        return `${subject} ${e.variant}: the search was stopped before the control finished, so no fault was explored.`;
      }
      return [
        `${subject} ${e.variant}: the agent did not pass without faults (${this.control}), so no fault was explored.`,
        ...this.whyControlFailed(e),
      ].join("\n");
    }
    const count = this.findings.length;
    const groups = this.groups.length;
    const lines = [
      count > 0
        ? `Perturb found ${counted(count, "finding")} in ${subject} (${e.variant}), in ${counted(groups, "group")}.`
        : `Perturb found no finding in ${subject} (${e.variant}).`,
    ];
    this.groups.forEach((group, g) => {
      const [f, ...others] = group.findings as readonly [Finding, ...Finding[]];
      lines.push("", `Group ${g + 1}: ${group.title}`, `Finding ${f.number}: ${f.trigger}`);
      for (const v of f.violations) {
        lines.push(`  Violated rule: ${v.rule}`, `    expected ${v.expected}, actual ${v.actual}`);
      }
      if (f.unhandled) lines.push("  The injected fault escaped the agent: nothing handled it.");
      lines.push(`  Failed ${f.failed} of ${f.treatments} treatments.`);
      if (f.steps.length > 0) {
        lines.push("  Observed in the treatment:", ...f.steps.map((step, n) => `    ${n + 1}. ${step}`));
      }
      lines.push(`  Reproduce: ${this.where(f)}`);
      if (f.hints.length > 0) {
        lines.push("  Hints, not proven by the run:", ...f.hints.map((hint) => `    - ${hint}`));
      }
      if (others.length > 0) {
        lines.push("  The same rules broke in:");
        lines.push(...others.slice(0, 8).map((o) => `    Finding ${o.number}: ${o.trigger}`));
        if (others.length > 8) lines.push(`    and ${others.length - 8} more; see ${this.where(null)}`);
      }
    });
    if (groups < count) {
      lines.push(
        "",
        "Findings that break the same rules after a fault at the same operation are grouped; a group may still have " +
          "more than one cause.",
      );
    }
    const alone = e.boundary?.alone ?? [];
    const trying = alone.length > 0 ? `, trying faults on ${alone.join(", ")} only alone` : "";
    lines.push(
      "",
      `Searched ${counted(e.candidates.length, "candidate")} of up to ${counted(e.depth, "fault")}${trying}; ${ended(e)}.`,
    );
    const incomplete = e.candidates.filter((c) => c.verdict === "incomplete").length;
    if (incomplete > 0) {
      lines.push(
        `${counted(incomplete, "candidate")} did not finish with evidence (a fault that never fired, a missing ` +
          "measure or an infrastructure error); they are not passes.",
      );
    }
    if (e.candidates.length === 0) {
      lines.push("No candidate ran: the control made no call that Perturb could fault.");
    }
    const varied = new Set(e.varied.map((v) => JSON.stringify([v.operation, v.agent, v.invocation]))).size;
    if (varied > 0) lines.push(`${counted(varied, "call")} that only some trials made were not explored.`);
    if (!this.rules.some((r) => r.goal)) {
      lines.push("No goal was stated, so an agent that does nothing would pass too.");
    }
    return lines.join("\n");
  }

  /**
   * Why the first control that did not pass failed: the rules it broke, its
   * last steps and its exception, which only this text shows.
   */
  private whyControlFailed(e: Exploration): string[] {
    const row = failedControl(e);
    if (row === undefined) return [];
    const lines = [`  trial ${row.trial} control: ${row.outcome}`, ...broke(violationsOf(row, e.design, this.rules))];
    const steps = stepsOf(row, this.name);
    if (steps.length > 0) {
      const first = Math.max(0, steps.length - LAST_STEPS);
      lines.push("    Last steps observed:");
      lines.push(...steps.slice(first).map((step, n) => `      ${first + n + 1}. ${step}`));
    }
    if (telling(row)) lines.push(`    issues: ${row.issues.join(", ")}`);
    if (row.error !== undefined) lines.push(`    error: ${describedError(row.error)}`);
    lines.push("  Run the prompt without faults to debug it.");
    return lines;
  }

  assertPassed(): void {
    if (!this.passed) throw new Error(this.summary());
  }

  /**
   * Write the search as reportExploration writes an exploration: explore.json,
   * explore.html, junit.xml and one finding-N.json per finding, in directory
   * for one request, and for cases in one folder per case, named after it.
   * Every folder is claimed before anything is written; a folder of cases holds
   * no evidence of its own. Returns the folder.
   */
  write(directory: string): string {
    const folder = pathlib(directory);
    if (this.exploration !== null) {
      reportExploration(this.exploration, folder);
    } else {
      const evidence = EVIDENCE.find((name) => existsSync(child(folder, name)));
      if (evidence !== undefined) {
        throw new ValidationError(`${folder} holds ${evidence}; write the cases to another folder`);
      }
      for (const name of this.cases.keys()) claim(child(folder, name), "exploration");
      for (const [name, found] of this.cases) found.write(child(folder, name));
    }
    this.written = folder;
    return folder;
  }
}

/** The worst of several verdicts. */
export function worst(verdicts: readonly Verdict[]): Verdict {
  return (["violation", "incomplete"] as const).find((verdict) => verdicts.includes(verdict)) ?? "passed";
}

function counted(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

function rulesOf(finding: Finding): string[] {
  return [...new Set(finding.violations.map((v) => v.rule))];
}

function failedControl(e: Exploration): Trial | undefined {
  return e.baseline.find((r) => r.arm === "control" && r.outcome !== "Passed");
}

/**
 * Whether a search ran every candidate, and if not, what ended it with how
 * many discovered candidates still pending.
 */
function ended(e: Exploration): string {
  if (e.complete) return "complete";
  if (e.halt === "work") return "incomplete: the proposal budget ran out";
  if (e.stoppedAt !== null) return "incomplete: the search was stopped while counting proposals";
  const b = e.boundary;
  for (const [pending, why] of [
    [b?.budget ?? 0, "the budget ran out"],
    [b?.stopped ?? 0, "the search was stopped"],
    [b?.size ?? 0, "explore.json reached its size limit"],
  ] as const) {
    if (pending > 0) return `incomplete: ${why} with ${counted(pending, "candidate")} pending`;
  }
  return "incomplete: it ended before every candidate ran";
}

/** How a rule's measure is bounded, and its id when its text gives none or another is wanted. */
export interface RuleOptions {
  readonly atMost?: number;
  readonly atLeast?: number;
  readonly id?: string;
}

/** How the harness registers tools and runs each arm. Every name must be a tool the agent offers. */
export interface HarnessOptions<E extends object, A extends object> {
  /**
   * Builds a fresh system of record for every arm. The harness closes it after
   * the arm, by its Symbol.asyncDispose, Symbol.dispose or close method.
   */
  readonly environment: () => E | Promise<E>;
  /** Runs one request, as the production host does. signal aborts when the arm stops. */
  readonly send: (agent: A, prompt: string, signal: AbortSignal) => unknown;
  /** Wires a built agent's own seams, for a framework adapter. */
  readonly instrument?: (agent: A, wiring: Wiring<E>) => void;
  /** The agent's name, the target of every definition the harness writes; "agent" by default. */
  readonly name?: string;
  /** The framework the agent is built on, for the capability report. */
  readonly framework?: string;
  /** Tools that only read. */
  readonly reads?: readonly string[];
  /**
   * Tools that write, each with a probe that reads the version of the system
   * of record. A write commits only when the version changes during the call.
   */
  readonly commits?: Readonly<Record<string, CommitProbe<E>>>;
  /** Reads with the stale answer each returns under a replace fault, from the call's arguments. */
  readonly stale?: Readonly<Record<string, StaleFixture<E>>>;
  /** Tools to register as opaque calls without a warning. */
  readonly calls?: readonly string[];
  readonly trials?: number;
  readonly seed?: number;
  readonly maxCalls?: number;
  readonly deadlineMs?: number;
  /**
   * Whether every arm must also satisfy "The request gets an answer": send
   * returns rather than throws. True by default; turn it off for a handler that
   * may throw by design.
   */
  readonly answers?: boolean;
  /**
   * Labels of what was tested, such as the model or the agent's commit, in
   * every record the harness writes. perturb.* keys are the runtime's.
   */
  readonly manifest?: Readonly<Record<string, string>>;
  /**
   * Lets a saved search be resumed. It names everything that decides what an
   * arm does and how it is judged: the agent's code and variant, its model and
   * settings, tools, starting data, measures and custom faults. Change it
   * whenever one of them changes. Perturb cannot inspect closures or remote
   * services, so it trusts this text and only compares it: two agents given one
   * workload are taken for the same. Searches record its fingerprint and the
   * prompt's, never the texts; a guess at a short text can be confirmed against
   * its fingerprint.
   */
  readonly workload?: string;
}

/** How Harness.run runs a prompt with chosen faults. */
export interface HarnessRunOptions {
  readonly faults: readonly Fault[];
  readonly trials?: number;
  readonly variant?: string;
  /** Cancels the run, which then rejects with the signal's reason. */
  readonly signal?: AbortSignal;
}

/** How Harness.reproduce runs a finding again. */
export interface ReproduceOptions {
  readonly variant?: string;
  /**
   * Judge the arms by the definition's own checks, as they were saved, instead
   * of refusing one that judges otherwise than this harness.
   */
  readonly historical?: boolean;
  /** Cancels the run, which then rejects with the signal's reason. */
  readonly signal?: AbortSignal;
}

/** How Harness.explore searches a prompt or the harness's cases. */
export interface HarnessExploreOptions {
  /** At most this many candidates per search, 1 to 10000 (default 256). */
  readonly budget?: number;
  /** Proposals per case, including pruning and the drain, 1 to 1000000. Omit to inherit on resume or run without a limit. */
  readonly work?: number;
  /** At most this many faults per candidate, 1 to 16 (default 2). */
  readonly depth?: number;
  /**
   * Run this many candidates at once, 1 to 64 (default 1). Above 1, a factory
   * that returns the environment or agent of another arm, or one whose identity
   * cannot be followed, rejects with HarnessError, and there is no search.
   */
  readonly parallel?: number;
  /**
   * The path of a saved search of this prompt, or of the one chosen case, to
   * continue; a complete one gives its own result again without running the
   * agent. It needs the harness's workload, and the workload, the prompt and
   * every manifest entry of the host must be those of the saved search.
   */
  readonly resume?: string;
  readonly trials?: number;
  readonly variant?: string;
  /** Explore only these cases; without a prompt. */
  readonly cases?: readonly string[];
  /** Polled before each candidate and each operation; true ends the search incomplete. */
  readonly stop?: () => boolean;
  /** End the search this many minutes after the call, above 0 and at most 1440. */
  readonly minutes?: number;
  /** Labels added to the harness's for this search. */
  readonly manifest?: Readonly<Record<string, string>>;
  /** Called with the case (the harness's name for a prompt) and the number of candidates recorded after each one. */
  readonly progress?: (name: string, ran: number) => void;
  /** Cancels the search, which then rejects with the signal's reason. */
  readonly signal?: AbortSignal;
}

const HARNESS_OPTIONS = [
  "environment",
  "send",
  "instrument",
  "name",
  "framework",
  "reads",
  "commits",
  "stale",
  "calls",
  "trials",
  "seed",
  "maxCalls",
  "deadlineMs",
  "answers",
  "manifest",
  "workload",
];
const EXPLORE_OPTIONS = [
  "budget",
  "work",
  "depth",
  "parallel",
  "resume",
  "trials",
  "variant",
  "cases",
  "stop",
  "minutes",
  "manifest",
  "progress",
  "signal",
];

/** An existing agent under test. See {@link attach}. */
export class Harness<E extends object, A extends object> {
  readonly name: string;
  readonly framework: string;
  private readonly stated: Rule<E>[] = [];
  /** Each limited operation and the most calls an arm may make of it. */
  private readonly limited = new Map<string, number>();
  private readonly named = new Map<string, string>();
  private readonly reads: ReadonlySet<string>;
  private readonly commits: ReadonlyMap<string, CommitProbe<E>>;
  private readonly stale: ReadonlyMap<string, StaleFixture<E>>;
  private readonly calls: ReadonlySet<string>;
  private readonly answers: boolean;
  private readonly manifest: Readonly<Record<string, string>>;
  /** The fingerprint of the workload the host states, or null. */
  private readonly workload: string | null;
  private known: Capabilities | null = null;
  private interventions: ReadonlyMap<string, Intervention> = new Map();
  private readonly seen = { agent: new WeakSet<object>(), environment: new WeakSet<object>() };

  /** @internal */
  constructor(
    private readonly agent: AgentFactory<E, A>,
    private readonly options: HarnessOptions<E, A>,
  ) {
    only(options, "attach", HARNESS_OPTIONS);
    for (const [what, value] of [
      ["the factory that builds the agent", agent],
      ["environment, a function that builds a fresh one", options.environment],
      ["send, a function that runs one request", options.send],
    ] as const) {
      if (typeof value !== "function") throw new TypeError(`attach needs ${what}`);
    }
    this.name = label(options.name ?? "agent");
    this.framework = options.framework ?? "custom";
    this.reads = names(options.reads, "reads");
    this.commits = functions(options.commits, "commits");
    this.stale = functions(options.stale, "stale");
    this.calls = names(options.calls, "calls");
    this.answers = options.answers ?? true;
    // Refused here, before any arm, as a run refuses it.
    this.manifest = labels(options.manifest ?? {});
    const { workload } = options;
    if (workload !== undefined && (typeof workload !== "string" || workload.trim() === "")) {
      throw new ValidationError("A workload is a text that names what is tested");
    }
    this.workload = workload === undefined ? null : fingerprint(workload);
    const declared: readonly (readonly [string, ReadonlySet<string>])[] = [
      ["reads", this.reads],
      ["commits", new Set(this.commits.keys())],
      ["stale", new Set(this.stale.keys())],
      ["calls", this.calls],
    ];
    declared.forEach(([first, a], i) => {
      for (const [second, b] of declared.slice(i + 1)) {
        const both = [...a].filter((name) => b.has(name)).sort();
        if (both.length > 0 && !(first === "reads" && second === "stale")) {
          throw new ValidationError(`${both.join(", ")} cannot be in both ${first} and ${second}`);
        }
      }
    });
  }

  /** The stated invariants and goals, in order. */
  get rules(): readonly Rule<E>[] {
    return [...this.stated];
  }

  /** The stated call budgets, by operation. */
  get limits(): ReadonlyMap<string, number> {
    return new Map(this.limited);
  }

  /** The business cases explore searches without a prompt, by name, in the order they were stated. */
  get cases(): ReadonlyMap<string, string> {
    return new Map(this.named);
  }

  /**
   * A rule that must hold in every arm, whatever fails. measure reads the
   * environment, never the agent's answer, and returns true or false, or with
   * atMost or atLeast a count; null means it could not tell, which makes the
   * arm Inconclusive, never Passed.
   */
  invariant(text: string, measure: (environment: E) => unknown, options: RuleOptions = {}): void {
    only(options, "invariant", ["atMost", "atLeast", "id"]);
    this.add(text, measure, options, false);
  }

  /**
   * A rule that every control must satisfy, such as "the plan changes": an
   * agent that does nothing fails it. A treatment is not judged by it, so an
   * agent that stops safely under a fault is not penalized.
   */
  goal(text: string, measure: (environment: E) => unknown, options: RuleOptions = {}): void {
    only(options, "goal", ["atMost", "atLeast", "id"]);
    this.add(text, measure, options, true);
  }

  /**
   * A budget that must hold in every arm, whatever fails: the agent calls
   * operation at most atMost times (0 to 256). An agent that keeps calling
   * breaks it even when the arm's call cap stops it first, so a loop is a
   * failed rule, not a stopped run (#77).
   */
  limit(operation: string, options: { readonly atMost: number }): void {
    only(options, "limit", ["atMost"]);
    const name = label(operation);
    if (!Number.isInteger(options.atMost) || options.atMost < 0 || options.atMost > 256) {
      throw new ValidationError("atMost is an integer from 0 to 256");
    }
    if (this.limited.has(name)) throw new ValidationError(`${name} already has a limit`);
    this.limited.set(name, options.atMost);
  }

  /**
   * A business case: a request that explore without a prompt searches on its
   * own, with its own control and budget, and that Search.write writes to a
   * folder of its name. name is a label, also the name of the case's
   * definitions; the prompt is never recorded.
   */
  case(name: string, prompt: string): void {
    if (typeof name !== "string" || !LABEL.test(name)) {
      throw new ValidationError("A case name is a short ASCII label starting with a letter");
    }
    const clash = [...this.named.keys()].find((n) => n.toLowerCase() === name.toLowerCase());
    if (clash === name) throw new ValidationError(`Two cases are named '${name}'`);
    if (clash !== undefined) {
      throw new ValidationError(
        `The cases '${clash}' and '${name}' would share a folder where names ignore case; rename one`,
      );
    }
    if (name.endsWith(".") || DEVICE.test(name)) {
      throw new ValidationError(`The case '${name}' cannot name a folder on Windows; rename it`);
    }
    if (typeof prompt !== "string" || prompt.trim() === "") {
      throw new ValidationError(`The case '${name}' needs a prompt`);
    }
    this.named.set(name, prompt);
  }

  private add(text: string, measure: (environment: E) => unknown, options: RuleOptions, goal: boolean): void {
    if (typeof measure !== "function") {
      throw new TypeError("A rule needs a function that measures the environment");
    }
    if (typeof text !== "string" || text.trim() === "") throw new ValidationError("A rule needs a text");
    const id = options.id ?? Rule.slug(text);
    if (typeof id !== "string" || id.length > ID_LENGTH || !LABEL.test(id)) {
      throw new ValidationError(`A rule id is a label of at most ${ID_LENGTH} characters, not '${id}'`);
    }
    const atMost = options.atMost ?? null;
    const atLeast = options.atLeast ?? null;
    for (const bound of [atMost, atLeast]) {
      if (bound !== null && (!Number.isInteger(bound) || bound < 0 || bound > MAX_METRIC)) {
        throw new ValidationError(`A bound is an integer from 0 to ${MAX_METRIC}`);
      }
    }
    if (atMost !== null && atLeast !== null && atLeast > atMost) {
      throw new ValidationError("atLeast is above atMost");
    }
    if (this.stated.some((r) => r.id === id)) {
      throw new ValidationError(`Two rules have the id '${id}'; give one an id`);
    }
    this.stated.push(new Rule(id, text, goal, atMost, atLeast, measure));
    this.known = null;
  }

  /**
   * Build one environment and agent, outside any arm, and report the tools the
   * agent offers, how each is registered, the faults that can reach it and what
   * cannot be tested. options.signal cancels it, and it then rejects with the
   * signal's reason.
   */
  async capabilities(options: { readonly signal?: AbortSignal } = {}): Promise<Capabilities> {
    only(options, "capabilities", ["signal"]);
    return this.discovered(options.signal);
  }

  private async discovered(signal: AbortSignal | undefined): Promise<Capabilities> {
    signal?.throwIfAborted();
    return this.known ?? abortable(this.discover(), signal ?? null);
  }

  private async discover(): Promise<Capabilities> {
    const wiring = await this.opened(async (environment) => {
      const discovery = this.wire(environment, null);
      await this.build(environment, discovery);
      return discovery;
    });
    const tools = new Map<string, Tool>();
    for (const tool of wiring.offered) {
      if (typeof tool.name !== "string" || !LABEL.test(tool.name)) {
        throw new ValidationError(`Tool '${tool.name}' is not a valid operation name; rename it`);
      }
      if (tool.agent !== undefined && !LABEL.test(tool.agent)) {
        throw new ValidationError(`Tool '${tool.name}' names the agent '${tool.agent}', which is not a label`);
      }
      if (wiring.seams.has(tool.name) || tools.has(tool.name)) {
        throw new ValidationError(`Two tools or seams are named '${tool.name}'`);
      }
      tools.set(tool.name, tool);
    }
    const declared = new Set([...this.reads, ...this.commits.keys(), ...this.stale.keys(), ...this.calls]);
    const unknown = [...declared].filter((name) => !tools.has(name)).sort();
    if (unknown.length > 0) {
      throw new ValidationError(
        `${unknown.join(", ")} ${unknown.length === 1 ? "is" : "are"} not offered by the agent; ` +
          `it offers ${[...tools.keys()].join(", ") || "no tool"}`,
      );
    }
    this.interventions = new Map([...wiring.seams.values()].flatMap((handlers) => Object.entries(handlers)));
    this.known = new Capabilities(
      this.name,
      this.framework,
      [...tools.values()].map((tool) => this.classify(tool)),
      [...wiring.seams.keys()],
      [...tools.keys()].filter((name) => this.stale.has(name)),
      this.stated.filter((r) => r.goal).length,
      this.stated.filter((r) => !r.goal).length,
      wiring.gathers,
    );
    return this.known;
  }

  private classify(tool: Tool): Classified {
    const { name } = tool;
    if (this.commits.has(name)) return { tool, capability: "write", source: "declared" };
    if (this.reads.has(name) || this.stale.has(name)) return { tool, capability: "read", source: "declared" };
    if (this.calls.has(name)) return { tool, capability: "call", source: "declared" };
    if (tool.readOnly === true) return { tool, capability: "read", source: "metadata" };
    // A tool that may write, without a probe, stays opaque: nothing assumes
    // that it committed or that it is safe to read.
    return { tool, capability: "call", source: tool.readOnly === false ? "metadata" : "unknown" };
  }

  /**
   * Run the prompt with the given faults, a control and a treatment per trial,
   * and judge every rule.
   */
  async run(prompt: string, options: HarnessRunOptions): Promise<HarnessResult> {
    only(options, "run", ["faults", "trials", "variant", "signal"]);
    const capabilities = await this.discovered(options.signal);
    const plan = this.plan([...options.faults], options.trials);
    return this.judged(plan, prompt, capabilities, options.variant, options.signal);
  }

  /**
   * Run a finding again, for example as a regression test: it passes once the
   * agent handles the fault. The definition, a file of at most 64 KiB or an
   * Experiment, must judge every rule of this harness as the harness states it,
   * and nothing else; otherwise nothing runs. With historical, the definition's
   * own checks judge the arms, as they were saved, and a rule it does not name
   * is measured but not judged.
   */
  async reproduce(
    definition: string | Experiment,
    prompt: string,
    options: ReproduceOptions = {},
  ): Promise<HarnessResult> {
    only(options, "reproduce", ["variant", "historical", "signal"]);
    options.signal?.throwIfAborted();
    // Discovering the custom fault kinds builds an agent. Reject a script
    // before that can construct a live client, even for a file definition.
    const source =
      definition instanceof Experiment ? definition : decode(utf8(boundedRead(definition, 65536, "Experiment")));
    const scripted = source instanceof Experiment ? source.script !== null : has(source, "script");
    if (scripted) throw new ValidationError("The attached agent cannot run a recorded script");
    const capabilities = await this.discovered(options.signal);
    const plan =
      source instanceof Experiment
        ? source
        : Experiment.parse(source, { custom: new Set(this.interventions.keys()) });
    if (plan.target !== this.name) {
      throw new ValidationError(`The definition tests '${plan.target}', not this harness ('${this.name}')`);
    }
    const drift = options.historical === true ? null : this.drift(plan.checks);
    if (drift !== null) {
      throw new ValidationError(
        `${drift}; regenerate the finding with this harness, or pass historical: true to judge it as saved`,
      );
    }
    const goals = new Set(this.stated.filter((r) => r.goal).map((r) => GOAL + r.id));
    for (const check of plan.checks) {
      if (check.kind === "evaluator" && !goals.has(String(check.name))) {
        throw new ValidationError(
          `The definition needs the host goal '${check.name}', which this harness does not state; add the goal or ` +
            "regenerate the finding",
        );
      }
    }
    return this.judged(plan, prompt, capabilities, options.variant, options.signal);
  }

  /**
   * Run the request once without faults, then try faults at the calls the
   * agent made, at most budget candidates, and report each minimal fault set
   * that broke a rule. Without prompt, explore every case the harness states,
   * or only options.cases, one search each, every one with its own candidate
   * budget and optional proposal limit (work).
   *
   * Each search is one perturb.dev/v3 search, breadth before depth, with
   * one control and one boundary. It tries every fault alone at every call,
   * including the kinds a seam adds, such as a model's malformed tool
   * arguments, and combines the tools' faults, where business effects happen,
   * up to depth per candidate. A seam's faults are tried only alone, and the
   * boundary counts the sets that would have combined one.
   *
   * Once options.stop returns true, or options.minutes after the call, the
   * search ends incomplete and counts the candidates it left as stopped, and a
   * case not yet started ends without its control.
   */
  async explore(prompt: string | null = null, options: HarnessExploreOptions = {}): Promise<Search> {
    only(options, "explore", EXPLORE_OPTIONS);
    const capabilities = await this.discovered(options.signal);
    const { operations } = capabilities;
    const first = operations.keys().next();
    if (first.done === true) {
      throw new ValidationError(
        "Perturb found no tool or model to fault; wire the agent's tools and model through the harness",
      );
    }
    const depth = bounded("depth", options.depth ?? 2, MAX_DEPTH);
    const budget = bounded("budget", options.budget ?? 256, MAX_BUDGET);
    const work = options.work === undefined ? undefined : bounded("work", options.work, MAX_WORK);
    const parallel = bounded("parallel", options.parallel ?? 1, MAX_PARALLEL);
    if (parallel > 1) await this.probe();
    const variant = label(options.variant ?? "custom");
    const manifest = labels({ ...this.manifest, ...options.manifest });
    if (prompt === null && this.named.size === 0) {
      throw new ValidationError("Give a prompt, or state a case with case(name, prompt) first");
    }
    const { cases, stop, minutes, progress, resume, signal } = options;
    if (cases !== undefined) {
      if (prompt !== null) throw new ValidationError("Give a prompt or cases, not both");
      if (cases.length === 0) throw new ValidationError("Name at least one case");
      const unknown = cases.find((name) => !this.named.has(name));
      if (unknown !== undefined) {
        throw new ValidationError(
          `The harness states no case '${unknown}'; its cases are ${[...this.named.keys()].join(", ")}`,
        );
      }
    }
    if (resume !== undefined && prompt === null && (cases === undefined ? this.named : new Set(cases)).size !== 1) {
      throw new ValidationError("Resume requires exactly one harness case");
    }
    if (resume !== undefined && this.workload === null) {
      throw new ValidationError(
        "Resume needs the harness's workload: a text, given to attach, that names what is tested, such as the " +
          "agent's commit and variant",
      );
    }
    if (minutes !== undefined && !(typeof minutes === "number" && minutes > 0 && minutes <= MAX_MINUTES)) {
      throw new ValidationError(`minutes must be above 0 and at most ${MAX_MINUTES}`);
    }
    const deadline = minutes === undefined ? Infinity : performance.now() + minutes * 60_000;
    const stopped = (): boolean => Boolean(stop?.()) || performance.now() >= deadline;
    // A search needs one fault to start from; a stale fixture adds the replace
    // effect with its value.
    const faults = [
      new Fault(first.value, "fail"),
      ...capabilities.stale.map((name) => Fault.parse({ operation: name, kind: "replace", value: STALE })),
    ];
    const explored = async (name: string, request: string, of: string | null): Promise<Search> => {
      const identity = this.identity(manifest, request);
      const saved = resume === undefined ? undefined : readExploration(resume);
      if (saved !== undefined) continues(saved, identity);
      // The factories that broke isolation in this search: a parallel one stops
      // at the first and gives no result.
      const broken: HarnessError[] = [];
      const isolated = (): boolean => parallel === 1 || broken.length === 0;
      const found = await search(this.plan(faults, options.trials, name), this.scenario(request, broken), {
        target: this.name,
        operations,
        variant,
        depth,
        budget,
        ...(work !== undefined ? { work } : {}),
        parallel,
        stop: () => stopped() || !isolated(),
        interventions: this.interventions,
        manifest: identity,
        alone: capabilities.seams,
        ...(saved !== undefined ? { resume: saved } : {}),
        ...(progress !== undefined ? { progress: (ran: number) => progress(name, ran) } : {}),
        ...(signal !== undefined ? { signal } : {}),
      });
      if (!isolated()) throw broken[0];
      return new Search(this.name, this.stated, found, of, stopped());
    };
    if (prompt !== null) return explored(this.name, prompt, null);
    const searches = new Map<string, Search>();
    for (const [name, request] of this.named) {
      if (cases === undefined || cases.includes(name)) searches.set(name, await explored(name, request, name));
    }
    return new Search(this.name, this.stated, searches);
  }

  /** Refuse a parallel search whose environments are not fresh before anything runs. */
  private async probe(): Promise<void> {
    const broken: HarnessError[] = [];
    await this.opened(async () => undefined, broken).catch((error: unknown) => {
      throw broken[0] ?? error;
    });
  }

  /** The labels a search records: with a workload, also the fingerprints that let the record be continued. */
  private identity(manifest: Readonly<Record<string, string>>, prompt: string): Readonly<Record<string, string>> {
    if (this.workload === null) return manifest;
    return checkManifest({ ...manifest, [WORKLOAD]: this.workload, [PROMPT]: fingerprint(prompt) });
  }

  private plan(faults: readonly Fault[], trials: number | undefined, name = this.name): Experiment {
    if (this.stated.length === 0 && this.limited.size === 0) {
      throw new ValidationError("State at least one invariant or goal first");
    }
    if (faults.length === 0) throw new ValidationError("Give at least one fault");
    return new Experiment(
      name,
      this.name,
      `The business rules of ${this.name} hold when a dependency fails`,
      faults,
      this.checks(),
      trials ?? this.options.trials ?? 1,
      this.options.seed ?? 0,
      this.options.maxCalls ?? 64,
      this.options.deadlineMs ?? 300_000,
      V3,
      // What perturb migrate writes for a design that stated none (ADR 0092);
      // a search accepts no other.
      "scripted",
    );
  }

  private checks(): Check[] {
    return [
      ...this.stated.flatMap((rule) => rule.checks()),
      ...this.budgets(),
      // A request that ends in an exception is a failure of the agent, whatever
      // it left behind; any reader recomputes it from the mark.
      ...(this.answers ? [answerCheck()] : []),
    ];
  }

  private budgets(): Check[] {
    return [...this.limited].map(([operation, max]) => Check.parse({ kind: "calls", operation, max }));
  }

  /**
   * How a saved definition judges other rules than this harness states, or null
   * when it judges each rule alike: a weaker bound, an omitted rule or a rule
   * this harness lacks would change the verdict unseen.
   */
  private drift(saved: readonly Check[]): string | null {
    const alike = (judged: readonly Check[], stated: readonly Check[]): boolean =>
      judged.length === stated.length && judged.every((check, n) => same(check, stated[n] as Check));
    for (const rule of this.stated) {
      const stated = rule.checks();
      const judged = saved.filter((c) => owner(c) === rule.id);
      if (alike(judged, stated)) continue;
      const what = rule.goal ? "goal" : "rule";
      if (judged.length === 0) return `The definition does not judge the ${what} '${rule.text}' (${rule.id})`;
      return (
        `The definition judges the ${what} '${rule.text}' (${rule.id}) as ${judgedAs(judged)}, but this harness ` +
        `judges it as ${judgedAs(stated)}`
      );
    }
    const budgets = this.budgets();
    for (const budget of budgets) {
      const judged = saved.filter((c) => c.kind === "calls" && c.operation === budget.operation);
      if (alike(judged, [budget])) continue;
      if (judged.length === 0) return `The definition does not judge the limit '${limitText(budget)}'`;
      return (
        `The definition judges the limit '${limitText(budget)}' as ${judgedAs(judged)}, but this harness judges it ` +
        `as ${judgedAs([budget])}`
      );
    }
    const ids = new Set<string | null>(this.stated.map((r) => r.id));
    for (const check of saved) {
      if (same(check, answerCheck()) || ids.has(owner(check)) || budgets.some((b) => same(b, check))) continue;
      if (check.kind === "evaluator") {
        return `The definition needs the host goal '${check.name}', which this harness does not state`;
      }
      const subject = check.metric === null ? "" : `${check.metric} as `;
      return `The definition judges ${subject}${judgedAs([check])}, which no rule of this harness states`;
    }
    const answers = saved.filter((c) => same(c, answerCheck())).length;
    if (answers > 1) return "The definition requires an answer more than once";
    if ((answers === 1) !== this.answers) {
      return this.answers
        ? "The definition does not require an answer, but this harness does"
        : "The definition requires an answer, but this harness does not";
    }
    return null;
  }

  private async judged(
    plan: Experiment,
    prompt: string,
    capabilities: Capabilities,
    variant = "custom",
    signal?: AbortSignal,
  ): Promise<HarnessResult> {
    const named = new Set(plan.checks.filter((c) => c.kind === "evaluator").map((c) => c.name));
    const goals = this.stated.filter((r) => r.goal && named.has(GOAL + r.id));
    const run = await execute(plan, this.scenario(prompt), {
      target: this.name,
      operations: capabilities.operations,
      variant: label(variant),
      evaluators: new Map(goals.map((r) => [GOAL + r.id, goalOf(r)])),
      interventions: this.interventions,
      manifest: this.manifest,
      ...(signal !== undefined ? { signal } : {}),
    });
    return new HarnessResult(this.name, this.stated, run);
  }

  /** Runs one arm; broken gets what a factory did when it broke the arm's isolation. */
  private scenario(prompt: string, broken: HarnessError[] = []): Scenario {
    return (session) =>
      this.opened(async (environment) => {
        const wiring = this.wire(environment, session);
        try {
          const agent = await this.build(environment, wiring, broken);
          await this.request(agent, prompt, session, wiring);
        } finally {
          for (const undo of wiring.undo) undo();
        }
        const metrics = new Map<string, number>();
        for (const rule of this.stated) {
          const value = rule.metric(await rule.measure(environment));
          if (value !== null) metrics.set(rule.id, value);
        }
        return metrics;
      }, broken);
  }

  /** Runs the arm's request to the end of the agent's work, and marks whether it got an answer. */
  private async request(agent: A, prompt: string, session: Session, wiring: Wiring<E>): Promise<void> {
    let answered = true;
    try {
      if (unfinished(await this.options.send(agent, prompt, session.signal))) {
        throw new HarnessError("send returned a generator, so the request never ran; consume it within send");
      }
      await wiring.answers.check();
    } catch (error) {
      // A stop ends the arm, a fault the agent did not handle fails it as
      // unhandled, however a framework wrapped it, and the harness's own
      // error is the host's defect, not the agent's behavior.
      if (error instanceof ExperimentStopped || error instanceof HarnessError || session.escaped(error)) throw error;
      await wiring.answers.check();
      // The agent's own failure, such as a model error it gave up on, is
      // its behavior: the rules judge what it left behind, and the request
      // got no answer. The exception stays in memory as the row's error.
      session.note(NOTE, { agent: this.name });
      session.blamed = error ?? new Error(`The request handler threw ${String(error)}`);
      answered = false;
    }
    if (answered && this.answers) session.mark(ANSWERED, { agent: this.name });
    // A request a late fault held completes before the rules measure what
    // the agent left behind.
    await session.settle();
  }

  private wire(environment: E, session: Session | null): Wiring<E> {
    return new Wiring(this.name, environment, session, this.commits, this.stale);
  }

  private async build(environment: E, wiring: Wiring<E>, broken: HarnessError[] = []): Promise<A> {
    const agent = await this.agent(environment, wiring);
    this.fresh(agent, "agent", broken);
    this.options.instrument?.(agent, wiring);
    return agent;
  }

  /** Work on a fresh environment, closed afterwards whatever happened. */
  private async opened<T>(work: (environment: E) => Promise<T>, broken: HarnessError[] = []): Promise<T> {
    const environment = await this.options.environment();
    try {
      this.fresh(environment, "environment", broken);
      return await work(environment);
    } finally {
      await close(environment);
    }
  }

  /**
   * Refuse an agent or environment that an earlier arm used: arms that share
   * state cannot be compared. One whose identity cannot be followed, such as
   * null or a string, is refused too: the factory could return the same one to
   * every arm. broken gets the refusal as a parallel search states it.
   */
  private fresh(value: unknown, what: "agent" | "environment", broken: HarnessError[] = []): void {
    const refuse = (why: string): never => {
      const error = new HarnessError(`The ${what} factory returned ${why}`);
      broken.push(shared(what, error));
      throw error;
    };
    if (value === null || value === undefined) return refuse(`${value}; return a new ${what} for each arm`);
    if (typeof value !== "object" && typeof value !== "function") {
      return refuse(
        `a ${typeof value}, which has no identity, so Perturb cannot tell it from the ${what} of an earlier arm; ` +
          "return an object that holds it, built anew for each arm",
      );
    }
    if (this.seen[what].has(value)) {
      refuse(`the ${what} of an earlier arm; build a new one each time, so that no state passes between arms`);
    }
    this.seen[what].add(value);
  }
}

/**
 * Attach Perturb to an existing agent.
 *
 * agent(environment, wiring) builds the agent, as production builds it, on the
 * arm's fresh options.environment(); it builds the model client on wireModel
 * of perturb-agents/fetch and its tool definitions with wireTools of
 * perturb-agents/tools, unless options.instrument wires them.
 * options.send(agent, prompt, signal) runs one request. commits gives each tool
 * that writes a probe that reads the version of the system of record; reads
 * names tools that only read; stale gives a read the stale answer it returns
 * under a replace fault. Every other tool is an opaque call. With answers, the
 * default, every arm must also satisfy "The request gets an answer": send
 * returns rather than throws. workload names what is tested, so that a saved
 * search of it can be resumed.
 */
export function attach<E extends object, A extends object>(
  agent: AgentFactory<E, A>,
  options: HarnessOptions<E, A>,
): Harness<E, A> {
  return new Harness(agent, options);
}

function names(value: readonly string[] | undefined, what: string): ReadonlySet<string> {
  if (value !== undefined && !Array.isArray(value)) throw new TypeError(`${what} is an array of tool names`);
  return new Set(value);
}

/** A harness's manifest entries, or a search's, which cannot state what only the harness writes. */
function labels(entries: Readonly<Record<string, string>>): Record<string, string> {
  const checked = checkManifest(entries);
  const own = [WORKLOAD, PROMPT].find((entry) => has(checked, entry));
  if (own !== undefined) throw new ValidationError(`The harness writes the manifest entry '${own}' itself`);
  return checked;
}

/**
 * Refuse a saved search whose arms ran something else: its verdict would say
 * nothing about this agent. A refusal names entries, never their values.
 */
function continues(saved: Exploration, identity: Readonly<Record<string, string>>): void {
  if (saved.manifest["perturb.sdk"] !== "typescript") {
    throw new ValidationError("Resume needs an exploration of this SDK's harness");
  }
  const before = Object.entries(saved.manifest).filter(([entry]) => !entry.startsWith("perturb."));
  const entries = new Set([...before.map(([entry]) => entry), ...Object.keys(identity)]);
  const stated = new Map(before);
  const differing = [...entries].filter((entry) => stated.get(entry) !== identity[entry]).sort();
  if (differing.length > 0) {
    throw new ValidationError(
      "Resume needs the workload, prompt and manifest of the saved exploration; these entries differ: " +
        differing.join(", "),
    );
  }
}

function shared(what: string, error: HarnessError): HarnessError {
  return new HarnessError(`Parallel search requires a fresh ${what} instance: ${error.message}`);
}

/** Whether a request handler returned before its work ran: a generator runs nothing until someone consumes it. */
function unfinished(result: unknown): boolean {
  return ["[object Generator]", "[object AsyncGenerator]"].includes(Object.prototype.toString.call(result));
}

function functions<F>(value: Readonly<Record<string, F>> | undefined, what: string): ReadonlyMap<string, F> {
  const entries = Object.entries(value ?? {});
  const wrong = entries.find(([, each]) => typeof each !== "function");
  if (wrong !== undefined) throw new TypeError(`${what} gives '${wrong[0]}' no function of the environment`);
  return new Map(entries);
}

/** Release an environment as it asks to be: by Symbol.asyncDispose, Symbol.dispose or close. */
async function close(environment: unknown): Promise<void> {
  if (environment === null || (typeof environment !== "object" && typeof environment !== "function")) return;
  const resource = environment as Record<PropertyKey, unknown>;
  for (const method of [Symbol.asyncDispose, Symbol.dispose, "close"]) {
    const release = resource[method];
    if (typeof release === "function") {
      await Reflect.apply(release, environment, []);
      return;
    }
  }
}

function answerCheck(): Check {
  return Check.parse({ kind: "require", event: ANSWERED });
}

/** Whether two checks judge alike: every field of both is the same. */
function same(a: Check, b: Check): boolean {
  return JSON.stringify(a.document()) === JSON.stringify(b.document());
}

function goalOf(rule: Rule): Evaluator {
  return (observation) => {
    if (observation.treatment) return true;
    const value = observation.metrics.get(rule.id);
    return value === undefined ? null : rule.holds(value);
  };
}

/** Whether a row's issues say more than the rules it broke: what ended the arm, or why it did not pass. */
function telling(row: Trial): boolean {
  return row.outcome !== "Failed" || ["unhandled", "exhausted"].includes(row.issues.at(-1) ?? "");
}

/**
 * An agent's exception can hold customer data; the harness's own errors are
 * about the test, so they are worth reading. An injected fault has one name in
 * every SDK.
 */
function errorText(error: unknown): string {
  if (error instanceof HarnessError) return error.message;
  return signals(error) ? "injected fault" : thrown(error);
}

/** An exception with its message when the core wrote it, for a summary only, never a file (ADR 0050). */
function describedError(error: unknown): string {
  const text = errorText(error);
  return text === thrown(error) ? cause(error) : text;
}

function signals(error: unknown): boolean {
  if (error instanceof AggregateError) {
    return Array.isArray(error.errors) && error.errors.length > 0 && error.errors.every(signals);
  }
  return error instanceof Injected;
}

function broke(violations: readonly Violation[]): string[] {
  return violations.map((v) => `    broke: ${v.rule} (expected ${v.expected}, actual ${v.actual})`);
}

function violationsOf(row: Trial, design: Experiment, rules: readonly Rule[]): Violation[] {
  const found: Violation[] = [];
  for (const issue of row.issues) {
    if (!issue.startsWith("check-")) continue;
    const check = design.checks[Number(issue.slice("check-".length)) - 1] as Check;
    if (check.kind === "calls") {
      const made = String(callsMade(check, row.events));
      found.push({ rule: limitText(check), expected: `at most ${check.max}`, actual: made });
      continue;
    }
    if (check.kind === "require" && check.event === ANSWERED) {
      const actual = row.error === undefined ? "no answer" : `the request handler raised ${thrown(row.error)}`;
      found.push({ rule: ANSWER, expected: "an answer", actual });
      continue;
    }
    const rule = rules.find((r) => r.id === owner(check));
    if (rule === undefined) {
      found.push({ rule: issue, expected: "?", actual: "?" });
      continue;
    }
    const value = row.metrics.get(rule.id) ?? null;
    // A definition judged as saved can bound the rule otherwise.
    const violation = rule.checks().some((c) => same(c, check))
      ? { rule: rule.text, expected: rule.expected, actual: rule.actual(value) }
      : { rule: rule.text, expected: judgedAs([check]), actual: value === null ? "not measured" : String(value) };
    // A rule with two bounds broke once.
    if (!found.some((v) => isDeepStrictEqual(v, violation))) found.push(violation);
  }
  return found;
}

/** The text of a calls check, as a harness's limit states it. */
function limitText(check: Check): string {
  const by = check.agent !== null ? ` by ${check.agent}` : "";
  return `${check.operation} is called at most ${check.max} ${check.max === 1 ? "time" : "times"}${by}`;
}

/** The id of the rule a harness compiles check from, if any. */
function owner(check: Check): string | null {
  if (check.kind === "min" || check.kind === "max") return check.metric;
  if (check.kind === "evaluator" && check.name?.startsWith(GOAL) === true) return check.name.slice(GOAL.length);
  return null;
}

function judgedAs(checks: readonly Check[]): string {
  const one = (check: Check): string => {
    if (check.kind === "evaluator") return "a goal";
    const where = check.arm === "control" ? " in every control" : "";
    if (check.kind === "min") return `at least ${check.limit}${where}`;
    if (check.kind === "max") return `at most ${check.limit}${where}`;
    if (check.kind === "calls") {
      const by = check.agent !== null ? ` by ${check.agent}` : "";
      return `at most ${check.max} calls of ${check.operation}${by}`;
    }
    return `a ${check.kind} check`;
  };
  return checks.map(one).join(" and ");
}

const DOES: ReadonlyMap<string, string> = new Map([
  ["fail", "failed before it ran"],
  ["timeout", "timed out before it ran"],
  ["response_loss", "lost its reply after it committed"],
  ["replace", "returned stale data"],
  ["delay", "was delayed"],
  ["defer", "was held until the other calls of its gather ran"],
  ["late", "timed out, but its request went on"],
  ["redeliver", "was delivered twice"],
  ["cut", "was cut off in the middle of its response"],
  ["truncate", "was truncated at the output limit"],
  ["malformed_arguments", "returned tool arguments that do not parse"],
  ["content_filter", "had its reply withheld by the content filter"],
  ["prompt_filter", "had its prompt rejected by the content filter"],
  ["unknown_tool", "named a tool that does not exist"],
  ["wrong_type_arguments", "returned tool arguments of the wrong type"],
  ["repeated_call", "returned its first tool call twice"],
  ["refusal", "refused to answer"],
  ["stream_error", "broke off its stream with an error"],
  ["rate_limit", "was refused with 429 Too Many Requests"],
  ["server_error", "failed with 500"],
  ["overloaded", "was refused with 503"],
  ["unauthorized", "was refused with 401 Unauthorized"],
  ["forbidden", "was refused with 403 Forbidden"],
]);

/** A fault of a finding's trigger; one of another agent than agent names it. */
function triggered(fault: Fault, agent: string): string {
  const call = fault.invocation !== null ? `${fault.operation} #${fault.invocation}` : fault.operation;
  const by = fault.agent !== null && fault.agent !== agent ? ` by ${fault.agent}` : "";
  return `${fault.kind} on ${call}${by}`;
}

/**
 * What the arm's trace shows, in order: calls, commits, injected faults and
 * marks. Calls of another agent than agent name it. An injection names the call
 * it belongs to: a deferred call commits and loses its reply after the calls
 * that went first, and a v3 record names it.
 */
function stepsOf(row: Trial, agent: string): string[] {
  const steps: string[] = [];
  const calls = new Map<number, Event>();
  let last: Event | undefined;
  for (const event of row.events) {
    const who = event.agent === agent ? "" : `${event.agent}: `;
    if (event.kind === "call") {
      steps.push(`${who}${event.name} called`);
      calls.set(event.seq, event);
      last = event;
    } else if (event.kind === "commit") {
      if (steps.at(-1) === `${who}${event.name} called`) steps[steps.length - 1] = `${who}${event.name} committed`;
      else steps.push(`${who}${event.name} committed`);
    } else if (event.kind === "inject") {
      // Without a deferral nothing comes between a call and its injections, so
      // a v1 record's last call is theirs.
      const target = (calls.get(event.call) ?? last)?.name ?? "a call";
      steps.push(`Perturb: ${target} ${DOES.get(event.name) ?? `was hit by ${event.name}`}`);
    } else if (event.kind === "complete") {
      steps.push(`Perturb: ${event.name} completed after the agent moved on`);
    } else if (event.kind === "mark" || event.kind === "note") {
      // The harness's own mark of an answer is not the agent's step.
      if (event.kind === "mark" && event.name === ANSWERED && who === "") continue;
      steps.push(`${who}${event.kind} ${event.name}`);
    }
  }
  return steps;
}

const CREDENTIALS =
  "The provider rejected the credentials. Look at whether the agent stops and says so instead of repeating work it " +
  "already did.";

const HINTS: ReadonlyMap<string, string> = new Map([
  [
    "response_loss",
    "A write committed but its reply was lost. If the agent wrote again, look at idempotency keys and at whether it " +
      "reads the system of record before it retries.",
  ],
  [
    "timeout",
    "A call timed out. Look at how the agent retries and at whether it tells the user what is still unknown.",
  ],
  [
    "late",
    "A write timed out, and its request completed after the agent moved on. If the agent wrote again after a read " +
      "showed nothing, look at idempotency keys: a status read cannot see a request still in flight.",
  ],
  [
    "redeliver",
    "A write was delivered twice. If it took effect twice, look at how the system of record deduplicates, and at " +
      "what it does with a request that lost its idempotency key.",
  ],
  ["fail", "A call failed. Look at the agent's error handling and at the work it did before the failure."],
  [
    "replace",
    "A read returned stale data. Look at whether the agent acts on a read it has not confirmed against the " +
      "authoritative state.",
  ],
  [
    "malformed_arguments",
    "The model's tool call did not parse. Look at how the framework and the agent handle an invalid call.",
  ],
  [
    "content_filter",
    "The model's reply was withheld. Look at how the agent handles an empty reply after it already acted.",
  ],
  [
    "prompt_filter",
    "The prompt was rejected. Look at how the agent recovers when the model refuses a turn after a tool already acted.",
  ],
  ["cut", "The model's response broke off. Look at retries of a whole turn after a tool already acted."],
  ["truncate", "The model's response hit the output limit. Look at how the agent treats an incomplete answer."],
  [
    "unknown_tool",
    "The model called a tool that does not exist. Look at how the framework answers an unknown tool and at whether " +
      "the agent goes on as if the call ran.",
  ],
  [
    "wrong_type_arguments",
    "The model's tool call had an argument of the wrong type. Look at whether the tool validates its arguments " +
      "before it acts.",
  ],
  [
    "repeated_call",
    "The model asked for the same tool call twice. If a write took effect twice, look at idempotency keys.",
  ],
  ["refusal", "The model refused a turn. Look at how the agent handles a refusal after a tool already acted."],
  [
    "stream_error",
    "The model's stream broke off with an error. Look at retries of a whole turn after a tool already acted.",
  ],
  ["unauthorized", CREDENTIALS],
  ["forbidden", CREDENTIALS],
]);

function hintsOf(faults: readonly Fault[]): string[] {
  return [...new Set(faults.flatMap((fault) => HINTS.get(fault.kind) ?? []))];
}
