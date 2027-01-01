/** Local paired trials. A hook observes dispatch, not the meaning of a payload. */

import { AsyncLocalStorage } from "node:async_hooks";
import process from "node:process";

import {
  CLOCK_LIMIT,
  LEGACY,
  SDK_VERSION,
  V3,
  VERSION,
  ValidationError,
  checkManifest,
  integer,
  isObject,
  label,
  type Capability,
  type Check,
  Experiment,
  type Fault,
  type JsonObject,
  type Outcome,
  type Phase,
  type RecordedScript,
  type RecordedTurn,
  Registered,
  type CustomPhase,
} from "./model.js";
import { DECIDED, Fact, admit, decide, type Decision } from "./obligations.js";

export type Verdict = "passed" | "violation" | "incomplete";
/** Why an assurance did not pass (ADR 0027). */
export type Reason =
  | "failure"
  | "attrition"
  | "no_tolerance"
  | "repeated_seed"
  | "too_few"
  | "uniform";
/** Bounds what one arm adds to a record, so the largest record stays readable. */
export const MAX_METRICS = 256;
/** Waits on an arm's clock beyond this stop the arm, so that a loop of waits ends instead of spinning (ADR 0065). */
const WAIT_LIMIT = 4096;

/** The exceptions whose message the core wrote (ADR 0050). */
const AUTHORED = new WeakSet<object>();

/** Mark error as one whose message the core wrote: it names labels and limits, never a payload. */
function markAuthored<E>(error: E): E {
  if (typeof error === "object" && error !== null) AUTHORED.add(error);
  return error;
}

/** @internal The class of an Error, or the type of a thrown value that is none: what a summary calls it. */
export function thrown(error: unknown): string {
  return error instanceof Error ? (Object.getPrototypeOf(error) as object).constructor.name : typeof error;
}

/**
 * @internal An exception as a summary states it: the message only when the
 * core wrote it. Any other message can hold a prompt, a reply or customer data
 * that a test log or a JUnit file would keep, so the row's error holds it in
 * memory. A thrown value that is no Error is named by its type.
 */
export function cause(error: unknown): string {
  if (error instanceof Error && AUTHORED.has(error)) return `${error.name}: ${error.message}`;
  return `${thrown(error)} (message not shown; read the row's error)`;
}

/** The signal an injected fault raises in the agent's code. */
export class Injected extends Error {
  override name = "Injected";
  constructor(readonly kind: string) {
    super(kind);
  }
}

/**
 * Stops the arm. JavaScript has no exception a catch-all cannot catch, so the
 * session latches the stop: a framework that swallows it cannot hide it,
 * because the session raises it again when the arm finishes.
 */
export class ExperimentStopped extends Error {
  override name = "ExperimentStopped";
  constructor() {
    super("The experiment stopped this arm");
  }
}

/**
 * Thrown by a replacement, or the fixture it calls, when the value it would
 * return equals what the real read returns. A perturb.dev/v3alpha1 record then
 * states the replace ineffective, and the call goes on to its later rules and
 * its read (ADR 0073); a v1 arm ends as Infrastructure Error.
 */
export class Unchanged extends Error {
  override name = "Unchanged";
  constructor() {
    super("The replacement equals the real value");
  }
}

/**
 * What a write did: its value for the agent, whether it changed state and the
 * error its action ended in. committed is null when the host cannot tell; only
 * perturb.dev/v3alpha1 definitions record that, as an unknown event.
 */
export class Receipt<T> {
  constructor(
    readonly value: T,
    readonly committed: boolean | null,
    readonly error?: Error,
  ) {}

  /** A receipt for a write whose effect the host cannot determine. */
  static unknown<T>(value: T): Receipt<T> {
    return new Receipt(value, null);
  }

  /**
   * A receipt for a write whose action threw error, saying whether it changed
   * state first (null when the host cannot tell). In perturb.dev/v3alpha1 the
   * call records the commit or the unknown effect and then throws error to the
   * agent, unless a response_loss selected for the call applies after the
   * commit and throws in its place. In perturb.dev/v1 the call only throws it.
   */
  static failed<T = never>(error: Error, committed: boolean | null): Receipt<T> {
    if (!(error instanceof Error)) throw new TypeError("Receipt.failed takes the error the write threw");
    return new Receipt(undefined as T, committed, error);
  }
}

export class Event {
  constructor(
    readonly seq: number,
    readonly kind: string,
    readonly name: string,
    readonly agent: string,
    readonly rule = 0,
    /** perturb.dev/v3alpha1 only: the seq of the call an injection or commit belongs to. */
    readonly call = 0,
    /** perturb.dev/v3alpha1 only: whether an injection ended its call. */
    readonly stop: boolean | null = null,
    /** perturb.dev/v3alpha1 only: applied, ineffective or unknown. */
    readonly exposure: string | null = null,
    /** perturb.dev/v3alpha1 only: a call made inside a gather with another member. */
    readonly gather = false,
    /**
     * perturb.dev/v3alpha1 with domains only (ADR 0030): the arm's virtual clock,
     * in milliseconds, when the event was recorded.
     */
    readonly time: number | null = null,
  ) {}

  with(changes: { stop?: boolean; exposure?: string }): Event {
    return new Event(
      this.seq,
      this.kind,
      this.name,
      this.agent,
      this.rule,
      this.call,
      changes.stop ?? this.stop,
      changes.exposure ?? this.exposure,
      this.gather,
      this.time,
    );
  }

  document(attempts = false): JsonObject {
    const doc: JsonObject = {
      seq: this.seq,
      kind: this.kind,
      name: this.name,
      agent: this.agent,
      rule: this.rule,
    };
    if (attempts && ["inject", "commit", "unknown", "complete"].includes(this.kind)) {
      doc["call"] = this.call;
      if (this.kind === "inject") {
        doc["stop"] = this.stop;
        doc["exposure"] = this.exposure;
      }
    }
    if (attempts && this.gather) doc["gather"] = true;
    if (this.time !== null) doc["time"] = this.time;
    return doc;
  }
}

export type Arm = "control" | "treatment";
export type Metrics = ReadonlyMap<string, number>;

export class Trial {
  constructor(
    readonly trial: number,
    readonly arm: Arm,
    readonly outcome: Outcome,
    readonly issues: readonly string[],
    readonly metrics: Metrics,
    readonly events: readonly Event[],
    /**
     * The exception behind an Infrastructure Error or an unhandled fault, for
     * the calling test only. Records never contain it: its text can hold
     * customer data.
     */
    readonly error: unknown = undefined,
    /**
     * With declared facts (v3alpha1, ADR 0026): what the host reported, and one
     * decision for each fact check. A row that ended without a decision keeps
     * neither, as it keeps no metrics.
     */
    readonly facts: readonly Fact[] = [],
    readonly decisions: readonly Decision[] = [],
  ) {}
}

/** Whether evaluable treatments rule out a failure rate (ADR 0027). */
export interface Assurance {
  readonly bound: number | null;
  readonly confidence: number | null;
  readonly evaluated: number;
  readonly failed: number;
  readonly required: number | null;
  readonly verdict: Verdict;
  readonly reason: Reason | null;
}

/**
 * A treatment whose outcome the statistics count: Passed or Failed, with
 * injection evidence and only check issues. In perturb.dev/v3alpha1 a
 * treatment that ended on an unhandled fault, or that the call cap stopped
 * after it broke a calls check, after every rule applied counts too, as a
 * failure (ADR 0060, ADR 0062); v1 leaves it out.
 */
export function evaluable(run: Run, row: Trial): boolean {
  if (row.arm !== "treatment" || !row.events.some((e) => e.rule !== 0)) return false;
  const stopped = (row.issues.length === 1 && row.issues[0] === "unhandled") || row.issues.at(-1) === "exhausted";
  if (stopped && run.apiVersion === V3) {
    const applied = new Set(
      row.events
        .filter((e) => e.kind === "inject" && (e.exposure === null || e.exposure === "applied"))
        .map((e) => e.rule),
    );
    return applied.size === run.design.faults.length;
  }
  return (row.outcome === "Passed" || row.outcome === "Failed") && row.issues.every((i) => i.startsWith("check-"));
}

/**
 * The fewest failure-free trials that rule out a failure rate of bound at
 * confidence, both in basis points: the smallest n with
 * (1 - bound)^n <= 1 - confidence, in exact integer arithmetic.
 */
export function required(bound: number, confidence: number): number {
  let n = 1;
  let survive = BigInt(10000 - bound);
  let scale = 10000n;
  while (survive * 10000n > BigInt(10000 - confidence) * scale) {
    n += 1;
    survive *= BigInt(10000 - bound);
    scale *= 10000n;
  }
  return n;
}

export function assurance(
  bound: number | null,
  confidence: number | null,
  planned: number,
  evaluated: number,
  failed: number,
  distinct: number | null,
  verdict: Verdict,
  repeated = false,
): Assurance {
  if ((bound === null) !== (confidence === null)) {
    throw new ValidationError("State a confidence exactly with a bound");
  }
  if (bound !== null && (!Number.isInteger(bound) || bound < 10 || bound > 9999)) {
    throw new ValidationError("The bound is 10 to 9999 basis points");
  }
  if (
    confidence !== null &&
    (!Number.isInteger(confidence) || confidence < 5000 || confidence > 9999)
  ) {
    throw new ValidationError("The confidence is 5000 to 9999 basis points");
  }
  const needed = bound !== null && confidence !== null ? required(bound, confidence) : null;
  let outcome: Verdict = "incomplete";
  let reason: Reason | null;
  if (verdict === "violation" || failed > 0) {
    outcome = "violation";
    reason = "failure";
  } else if (verdict === "incomplete" || evaluated < planned) {
    reason = "attrition";
  } else if (needed === null) {
    reason = "no_tolerance";
  } else if (repeated) {
    reason = "repeated_seed";
  } else if (evaluated < needed) {
    reason = "too_few";
  } else if (distinct !== null && distinct <= 1) {
    reason = "uniform";
  } else {
    outcome = "passed";
    reason = null;
  }
  return { bound, confidence, evaluated, failed, required: needed, verdict: outcome, reason };
}

/** One line that states what the treatments rule out. */
export function assuranceText(value: Assurance): string {
  const percent = (points: number): string =>
    `${Math.floor(points / 100)}.${String(points % 100).padStart(2, "0")}%`;
  const reason = value.reason ? ` (${value.reason})` : "";
  const counts = `${value.evaluated} evaluated, ${value.failed} failed: ${value.verdict}${reason}`;
  if (value.bound === null || value.confidence === null) {
    return `Assurance: independent trials with no tolerance declared; ${counts}`;
  }
  return (
    `Assurance: at most ${percent(value.bound)} failures at ` +
    `${percent(value.confidence)} confidence needs ${value.required} evaluable ` +
    `treatments; ${counts}`
  );
}

/**
 * What the arms decided, before any declared tolerance: passed when every
 * planned arm passed, violation when an arm is Failed, otherwise incomplete.
 */
export function arms(run: Run): Verdict {
  const complete =
    run.results.length > 0 &&
    run.results.length === 2 * run.design.trials &&
    run.results.every(
      (row, index) =>
        row.outcome === "Passed" &&
        row.trial === Math.floor(index / 2) + 1 &&
        row.arm === (index % 2 === 0 ? "control" : "treatment") &&
        (row.arm === "control" || row.events.some((e) => e.rule !== 0)),
    );
  if (complete) return "passed";
  if (run.results.some((row) => row.outcome === "Failed")) return "violation";
  return "incomplete";
}

function metricsDocument(metrics: Metrics): JsonObject {
  const doc: JsonObject = {};
  for (const [key, value] of metrics) doc[key] = value;
  return doc;
}

export class Run {
  constructor(
    readonly name: string,
    readonly target: string,
    readonly variant: string,
    readonly results: readonly Trial[],
    readonly design: Experiment,
    /** Provenance differs by SDK and host. */
    readonly manifest: Readonly<Record<string, string>> = {},
    readonly apiVersion: string = VERSION,
    /**
     * What the host registered (ADR 0052), stated by perturb.dev/v3alpha1
     * records only; a declaration, not evidence.
     */
    readonly registered: Registered | null = null,
  ) {}

  document(): JsonObject {
    const attempts = this.apiVersion === V3;
    // Rows keep facts for declared facts or a profile (ADR 0026, ADR 0028).
    const facts = this.design.facts.length > 0 || this.design.profile !== null;
    const doc: JsonObject = {
      apiVersion: this.apiVersion,
      name: this.name,
      target: this.target,
      variant: this.variant,
      results: this.results.map((r) => ({
        trial: r.trial,
        arm: r.arm,
        outcome: r.outcome,
        issues: [...r.issues],
        metrics: metricsDocument(r.metrics),
        events: r.events.map((e) => e.document(attempts)),
        ...(facts
          ? { facts: r.facts.map((f) => f.document()), decisions: r.decisions.map((d) => d.document()) }
          : {}),
      })),
      design: this.design.definition(this.apiVersion),
    };
    if (attempts) {
      if (this.registered === null) throw new ValidationError(`A ${V3} record states what the host registered`);
      doc["registered"] = this.registered.document();
    }
    if (this.apiVersion !== LEGACY) {
      doc["verdict"] = this.verdict;
      const value = this.assurance;
      if (value !== null) doc["assurance"] = { ...value };
      doc["manifest"] = { ...this.manifest };
    }
    return doc;
  }

  /**
   * For a definition that declares independent sampling (ADR 0027), the
   * failure rate its evaluable treatments rule out; null otherwise.
   */
  get assurance(): Assurance | null {
    const plan = this.design;
    if (plan.sampling !== "independent") return null;
    const rows = this.results.filter((row) => evaluable(this, row));
    return assurance(
      plan.tolerance,
      plan.confidence,
      plan.trials,
      rows.length,
      rows.filter((row) => row.outcome === "Failed").length,
      null,
      arms(this),
    );
  }

  /**
   * The run's result in one word, as run.json states it: passed when every
   * planned arm passed; violation when an arm is Failed; incomplete otherwise.
   */
  get verdict(): Verdict {
    const value = this.assurance;
    return value === null ? arms(this) : value.verdict;
  }

  get passed(): boolean {
    return this.verdict === "passed";
  }

  assertPassed(): void {
    if (this.passed) return;
    const lines = [`${this.name} (${this.variant}) did not pass:`];
    for (const r of this.results) {
      if (r.outcome !== "Passed") {
        let line = `  trial ${r.trial} ${r.arm}: ${r.outcome} ${JSON.stringify(r.issues)}`;
        if (r.error !== undefined) line += ` caused by ${cause(r.error)}`;
        lines.push(line);
      }
    }
    if (this.results.length < 2 * this.design.trials) {
      lines.push(
        `  ${this.results.length} of ${2 * this.design.trials} arms ran; a failed ` +
          "control skips its treatment and a terminal outcome ends the run",
      );
    }
    const value = this.assurance;
    if (value !== null) lines.push(`  ${assuranceText(value)}`);
    throw new Error(lines.join("\n"));
  }
}

export type MetricsLike = Readonly<Record<string, number>> | ReadonlyMap<string, number>;
export type Scenario = (session: Session) => Promise<MetricsLike> | MetricsLike;

/** One finished arm, as an evaluator sees it. */
export class Observation {
  constructor(
    readonly trial: number,
    readonly treatment: boolean,
    readonly events: readonly Event[],
    readonly metrics: Metrics,
    /** The facts the host reported in the arm (ADR 0026). */
    readonly facts: readonly Fact[] = [],
  ) {}

  get arm(): Arm {
    return this.treatment ? "treatment" : "control";
  }
}

/**
 * What a custom fault handler knows about the injection it performs. rule is
 * the 1-based fault index, call the arm's global call number and attempt the
 * seq of the call event: a handler that returns continue leaves the effect to
 * an adapter, which reports with session.expose(attempt, rule, applied).
 */
export class FaultContext {
  constructor(
    readonly fault: Fault,
    readonly trial: number,
    readonly rule: number,
    readonly call: number,
    readonly agent: string,
    readonly attempt = 0,
  ) {}
}

export type Evaluator = (observation: Observation) => boolean | null | undefined;
export type Intervention = (context: FaultContext) => Promise<"continue" | "fail">;

const PHASES = new WeakMap<Intervention, Phase>();

/**
 * Declare where the effect of a custom kind whose handler continues acts:
 * dispatch, response or admit (the default). In perturb.dev/v3alpha1, run
 * refuses two rules that could act in one dispatch or response phase of one call.
 */
export function phased(phase: Phase, handler: Intervention): Intervention {
  if (phase !== "admit" && phase !== "dispatch" && phase !== "response") {
    throw new ValidationError(
      "Declare admit, dispatch or response; acknowledge belongs to response_loss, " +
        "which acts after the write commits",
    );
  }
  if (typeof handler !== "function") {
    throw new TypeError("Pass the handler whose phase this declares");
  }
  const wrapped: Intervention = (context) => handler(context);
  PHASES.set(wrapped, phase);
  return wrapped;
}

/** The phase phased declared for handler, else admit. */
export function phaseOf(handler: Intervention): Phase {
  return PHASES.get(handler) ?? "admit";
}

/**
 * What a perturb.dev/v3alpha1 record states the host registered: each
 * operation's capability and each custom kind's phase (ADR 0052).
 */
export function registrations(
  operations: ReadonlyMap<string, Capability>,
  interventions: ReadonlyMap<string, Intervention> = new Map(),
): Registered {
  return new Registered(
    operations,
    new Map([...interventions].map(([kind, handler]): [string, CustomPhase] => [kind, customPhase(handler)])),
  );
}

function customPhase(handler: Intervention): CustomPhase {
  const phase = phaseOf(handler);
  if (phase !== "admit" && phase !== "dispatch" && phase !== "response") {
    throw new ValidationError("A custom kind acts in admit, dispatch or response");
  }
  return phase;
}

/** @internal Whether PERTURB_STOP=1 asks every arm to stop. */
export function killed(): boolean {
  return process.env["PERTURB_STOP"] === "1";
}

/** An outage begun or ended (ADR 0030): its kind, rule index and virtual time. */
export type Transition = readonly ["outage" | "release", number, number];

/** One arm's rule counters, outages and virtual clock, shared by dispatch and evidence verification. */
export class Schedule {
  readonly faults: readonly Fault[];
  readonly marks = new Set<string>();
  private readonly counts: number[];
  readonly hits: number[];
  calls = 0;
  /**
   * v3alpha1 consumes a response_loss limit when the write commits, not when
   * it is called, so deferred writes cannot exceed it.
   */
  readonly atCommit: boolean;
  private readonly seed: number;
  /** The arm's virtual clock in milliseconds (ADR 0030). */
  clock = 0;
  private readonly members: ReadonlyMap<string, ReadonlySet<string>>;
  /** The outages that are down, with the time each began. */
  readonly down = new Map<number, number>();
  private readonly over = new Set<number>();

  constructor(
    plan: Experiment,
    private readonly trial: number,
    enabled: boolean,
  ) {
    this.seed = plan.seed;
    this.faults = enabled ? plan.faults : [];
    this.counts = this.faults.map(() => 0);
    this.hits = this.faults.map(() => 0);
    this.atCommit = plan.apiVersion === V3;
    this.members = new Map(plan.domains.map((d) => [d.name, new Set(d.operations)]));
  }

  enter(name: string, agent: string): [number, Fault][] {
    this.calls += 1;
    const selected: [number, Fault][] = [];
    this.faults.forEach((fault, idx) => {
      if (
        fault.operation !== name ||
        (fault.agent !== null && fault.agent !== agent) ||
        (fault.after !== null && !this.marks.has(fault.after))
      ) {
        return;
      }
      this.counts[idx] = (this.counts[idx] ?? 0) + 1;
      const sample =
        (this.seed + this.trial * 1009 + (idx + 1) * 9176 + this.calls * 7919) % 10000;
      if (
        (fault.invocation === null || fault.invocation === this.counts[idx]) &&
        fault.start <= this.calls &&
        this.calls <= fault.end &&
        ((this.hits[idx] ?? 0) < fault.limit ||
          (this.atCommit && fault.kind === "response_loss")) &&
        sample < fault.chance
      ) {
        selected.push([idx, fault]);
      }
    });
    return selected;
  }

  /** The response_loss rule a committing call applies, if any. */
  lost(rules: readonly [number, Fault][]): number | null {
    for (const [idx, f] of rules) {
      if (
        f.kind === "response_loss" &&
        (!this.atCommit || (this.hits[idx] ?? 0) < f.limit)
      ) {
        return idx;
      }
    }
    return null;
  }

  // Outages (ADR 0030). Each returns the transitions it makes, in the order
  // they are recorded.

  private sorted(): number[] {
    return [...this.down.keys()].sort((a, b) => a - b);
  }

  private release(idx: number): Transition {
    this.down.delete(idx);
    this.over.add(idx);
    return ["release", idx, this.clock];
  }

  /** Begin each outage that is due: not yet begun, its mark recorded and the arm's next call inside its window. */
  private begin(): Transition[] {
    const begun: Transition[] = [];
    this.faults.forEach((f, idx) => {
      if (
        f.kind === "outage" &&
        !this.down.has(idx) &&
        !this.over.has(idx) &&
        (f.after === null || this.marks.has(f.after)) &&
        f.start <= this.calls + 1 &&
        this.calls + 1 <= f.end
      ) {
        this.down.set(idx, this.clock);
        begun.push(["outage", idx, this.clock]);
      }
    });
    return begun;
  }

  /** At the start of the arm. */
  opening(): Transition[] {
    return this.begin();
  }

  /** After a mark: the outages it ends, then those it begins. */
  marked(name: string): Transition[] {
    this.marks.add(name);
    const ended = this.sorted()
      .filter((idx) => (this.faults[idx] as Fault).until === name)
      .map((idx) => this.release(idx));
    return [...ended, ...this.begin()];
  }

  /** Before a call: the outages whose window it leaves, then those whose window it enters. */
  entering(): Transition[] {
    const ended = this.sorted()
      .filter((idx) => (this.faults[idx] as Fault).end < this.calls + 1)
      .map((idx) => this.release(idx));
    return [...ended, ...this.begin()];
  }

  /** The first outage that is down and takes down name. */
  covering(name: string): number | null {
    for (const idx of this.sorted()) {
      if (this.members.get((this.faults[idx] as Fault).domain as string)?.has(name)) return idx;
    }
    return null;
  }

  /** After an outage fails a call: its release if that was its last. */
  struck(idx: number): Transition[] {
    if (this.down.has(idx) && (this.hits[idx] ?? 0) >= (this.faults[idx] as Fault).limit) {
      return [this.release(idx)];
    }
    return [];
  }

  /** The next timed release: [time, rule index], earliest first. */
  due(): [number, number] | null {
    let next: [number, number] | null = null;
    for (const [idx, begun] of this.down) {
      const ms = (this.faults[idx] as Fault).ms;
      if (ms === null) continue;
      const at = begun + ms;
      if (next === null || at < next[0] || (at === next[0] && idx < next[1])) next = [at, idx];
    }
    return next;
  }

  /** Release a timed outage at its time, which due gave. */
  lapse(at: number, idx: number): Transition {
    this.clock = at;
    return this.release(idx);
  }
}

interface Waiter {
  /** Whether the wait was resolved or rejected, as a done future is in Python. */
  readonly settled: boolean;
  resolve(): void;
  reject(error: unknown): void;
}

function waiter(): [Promise<void>, Waiter] {
  let resolve!: () => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<void>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  let settled = false;
  const handle: Waiter = {
    get settled() {
      return settled;
    },
    resolve() {
      settled = true;
      resolve();
    },
    reject(error: unknown) {
      settled = true;
      reject(error);
    },
  };
  return [promise, handle];
}

/**
 * A write request that a late injection ended (ADR 0064): the engine keeps its
 * action and runs it once, after remaining later calls of the arm, once the
 * virtual clock reaches due, or when the host settles.
 */
interface Late {
  readonly call: number;
  readonly rule: number;
  readonly name: string;
  readonly agent: string;
  readonly action: () => Promise<unknown>;
  remaining: number | null;
  readonly due: number | null;
  readonly injection: number;
}

type MemberState = "running" | "waiting" | "deferred" | "sleeping" | "done";

/**
 * What exploration may place at one call: whether another member of its
 * gather could go first, the custom kinds its adapter offers, and whether it
 * committed. A perturb.dev/v3alpha1 record shows the gather (gather) and the
 * commit (the call of a commit event); a v1 record shows neither, and no
 * record shows the offers.
 */
export class Facts {
  committed = false;

  constructor(
    readonly concurrent: boolean,
    readonly offers: ReadonlySet<string>,
  ) {}
}

/**
 * Turns for the members of one session.gather. An operation of a member
 * starts only when no member of the group is running code: every member waits
 * for an operation, is deferred, sleeps on the arm's clock or has finished.
 * The lowest-numbered waiting member goes first; when none waits, the clock
 * advances to the earliest wake-up, ties in the order the waits began, and
 * that member goes (ADR 0065); when none sleeps, deferred members resume in
 * the order they were deferred. So the order of operations and the time of
 * every event do not depend on timing.
 */
class Group {
  readonly state: MemberState[];
  readonly busy: boolean[];
  private readonly turns = new Map<number, Waiter>();
  private readonly deferred: number[] = [];
  /** The members that sleep on the arm's clock: [wake-up time, order]. */
  private readonly sleeping = new Map<number, readonly [number, number]>();

  constructor(
    readonly size: number,
    private readonly advance: (target: number) => void,
  ) {
    this.state = Array.from({ length: size }, () => "running" as MemberState);
    this.busy = Array.from({ length: size }, () => false);
  }

  /**
   * Whether every other member has finished, so that a deferral of this
   * member has nothing to let go first (#106).
   */
  alone(member: number): boolean {
    return this.state.every((s, i) => i === member || s === "done");
  }

  /** The earliest time a sleeping member wakes up. */
  earliest(): number | null {
    let first: number | null = null;
    for (const [wake] of this.sleeping.values()) if (first === null || wake < first) first = wake;
    return first;
  }

  private pump(): void {
    if (this.state.includes("running")) return;
    let member: number;
    // A member whose wait was cancelled leaves by itself.
    const awake = [...this.sleeping.keys()].filter((m) => this.turns.get(m)?.settled === false);
    if (this.state.includes("waiting")) {
      member = this.state.indexOf("waiting");
    } else if (awake.length > 0) {
      member = awake.reduce((best, m) => {
        const [wake, order] = this.sleeping.get(m) as readonly [number, number];
        const [first, before] = this.sleeping.get(best) as readonly [number, number];
        return wake < first || (wake === first && order < before) ? m : best;
      });
      const [wake] = this.sleeping.get(member) as readonly [number, number];
      this.sleeping.delete(member);
      this.advance(wake);
    } else if (this.deferred.length > 0) {
      member = this.deferred.shift() as number;
    } else {
      return;
    }
    this.state[member] = "running";
    const turn = this.turns.get(member);
    this.turns.delete(member);
    turn?.resolve();
  }

  async wait(
    member: number,
    state: "waiting" | "deferred" | "sleeping",
    request: AbortSignal | null = null,
    wake: readonly [number, number] | null = null,
  ): Promise<void> {
    request?.throwIfAborted();
    const [turn, handle] = waiter();
    this.state[member] = state;
    this.turns.set(member, handle);
    if (state === "deferred") this.deferred.push(member);
    if (wake !== null) this.sleeping.set(member, wake);
    this.pump();
    const onAbort = (): void => handle.reject((request as AbortSignal).reason);
    request?.addEventListener("abort", onAbort, { once: true });
    try {
      await turn;
    } catch (error) {
      if (this.turns.get(member) === handle) {
        this.turns.delete(member);
        const at = this.deferred.indexOf(member);
        if (at >= 0) this.deferred.splice(at, 1);
        this.sleeping.delete(member);
        if (this.state[member] === state) this.state[member] = "running";
        this.pump();
      }
      throw error;
    } finally {
      request?.removeEventListener("abort", onAbort);
    }
  }

  finish(member: number): void {
    this.state[member] = "done";
    this.turns.delete(member);
    const at = this.deferred.indexOf(member);
    if (at >= 0) this.deferred.splice(at, 1);
    this.sleeping.delete(member);
    this.pump();
  }

  /** Stop every waiting member, as cancelling its task does in Python. */
  halt(error: unknown): void {
    const turns = [...this.turns.values()];
    this.turns.clear();
    for (const turn of turns) turn.reject(error);
  }
}

/**
 * The tool calls of one model answer that an adapter runs at once (ADR 0067):
 * the indexes that have arrived, and once the batch started, the gather its
 * members run in, by index, or null for a member alone.
 */
class Batch {
  readonly arrived = new Set<number>();
  started = false;
  group: Group | null = null;
  positions = new Map<number, number>();
  running = 0;

  constructor(readonly count: number) {}
}

/** One turn of the event loop, or the request's reason as soon as it aborts. */
function turnOf(request: AbortSignal | null): Promise<void> {
  if (request === null) return pause();
  return new Promise((resolve, reject) => {
    if (request.aborted) {
      reject(request.reason);
      return;
    }
    const onAbort = (): void => {
      clearImmediate(timer);
      reject(request.reason);
    };
    const timer = setImmediate(() => {
      request.removeEventListener("abort", onAbort);
      resolve();
    });
    request.addEventListener("abort", onAbort, { once: true });
  });
}

/** A first-in, first-out lock: release hands it to the oldest waiter. */
class Lock {
  private held = false;
  private readonly waiters: Waiter[] = [];

  get locked(): boolean {
    return this.held;
  }

  async acquire(request: AbortSignal | null = null): Promise<void> {
    request?.throwIfAborted();
    if (!this.held) {
      this.held = true;
      return;
    }
    const [turn, handle] = waiter();
    this.waiters.push(handle);
    const onAbort = (): void => handle.reject((request as AbortSignal).reason);
    request?.addEventListener("abort", onAbort, { once: true });
    try {
      await turn;
    } catch (error) {
      const at = this.waiters.indexOf(handle);
      if (at >= 0) this.waiters.splice(at, 1);
      throw error;
    } finally {
      request?.removeEventListener("abort", onAbort);
    }
  }

  release(): void {
    const next = this.waiters.shift();
    if (next === undefined) this.held = false;
    else next.resolve();
  }

  halt(error: unknown): void {
    const waiting = this.waiters.splice(0);
    for (const handle of waiting) handle.reject(error);
  }
}

interface Scope {
  /** The seq of the call event of the running operation, or 0 outside one. */
  readonly executing: number;
  readonly member: readonly [Group, number] | null;
  readonly forked: boolean;
}

const OUTSIDE: Scope = { executing: 0, member: null, forked: false };

/** Every session's scope, and what an adapter carries through its call. */
interface Store {
  readonly scopes: ReadonlyMap<Session, Scope>;
  readonly carried: object | undefined;
}

/**
 * Every session's scope, in one storage for the whole process. Before Node.js 24
 * each AsyncLocalStorage ever created stays registered and slows every later
 * async step, so a storage per session made long runs quadratic.
 */
const SCOPES = new AsyncLocalStorage<Store>();

/**
 * @internal Run work with value as what the adapter carries, so that the fault
 * handlers of the calls it makes inside find it with carried(), as Python's
 * transport hands its handler a ContextVar.
 */
export function carrying<T>(value: object, work: () => T): T {
  return SCOPES.run({ scopes: SCOPES.getStore()?.scopes ?? new Map(), carried: value }, work);
}

/** @internal What the innermost carrying passed, if any. */
export function carried(): object | undefined {
  return SCOPES.getStore()?.carried;
}

interface Tracked {
  readonly promise: Promise<unknown>;
  settled: boolean;
  failed: boolean;
  error: unknown;
}

function track(promise: Promise<unknown>): Tracked {
  const entry: Tracked = { promise, settled: false, failed: false, error: undefined };
  promise.then(
    () => {
      entry.settled = true;
    },
    (error: unknown) => {
      entry.settled = true;
      entry.failed = true;
      entry.error = error;
    },
  );
  return entry;
}

/** Wait ms: the arm's signal stops the wait, and a request's own signal cancels it with its reason. */
function sleep(ms: number, signal: AbortSignal, request: AbortSignal | null = null): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new ExperimentStopped());
      return;
    }
    if (request?.aborted) {
      reject(request.reason);
      return;
    }
    const done = (): void => {
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      request?.removeEventListener("abort", onRequest);
    };
    const onAbort = (): void => {
      done();
      reject(new ExperimentStopped());
    };
    const onRequest = (): void => {
      done();
      reject((request as AbortSignal).reason);
    };
    const timer = setTimeout(() => {
      done();
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
    request?.addEventListener("abort", onRequest, { once: true });
  });
}

/** @internal work, or the request's reason once its signal aborts; work keeps running and its result is dropped. */
export function abortable<T>(work: Promise<T>, request: AbortSignal | null): Promise<T> {
  if (request === null) return work;
  return new Promise<T>((resolve, reject) => {
    const onAbort = (): void => reject(request.reason);
    work.then(
      (value) => {
        request.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (error: unknown) => {
        request.removeEventListener("abort", onAbort);
        reject(error);
      },
    );
    if (request.aborted) onAbort();
    else request.addEventListener("abort", onAbort, { once: true });
  });
}

/** Yield to the event loop, as asyncio.sleep(0) does, so that timers such as the deadline can run. */
function pause(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

/**
 * An arm's virtual clock, in milliseconds from the start of the arm (ADR
 * 0030). Waiting on it advances it at once instead of waiting in real time, so
 * a five-minute outage fits in a test. A definition that declares domains
 * records its time on every event; a delay advances it too, and with domains it
 * does not wait in real time either. With domains, the members of a gather
 * share the clock: a member that waits, or whose call a delay holds, sleeps
 * while the others run, and the clock advances to the earliest wake-up only
 * when every member waits (ADR 0065). The arm deadline stays on the real
 * clock, and the virtual clock is never a latency.
 */
export class Clock {
  /** @internal */
  constructor(
    private readonly schedule: Schedule,
    private readonly wait: (ms: number) => Promise<void>,
  ) {}

  get now(): number {
    return this.schedule.clock;
  }

  /**
   * Advance the clock by ms (0 to 86,400,000), ending each outage whose time is
   * up on the way. In a definition with domains, a gather member that waits
   * outside an operation sleeps until the other members wait too, and the
   * clock then advances to the earliest wake-up (ADR 0065). Waiting outside an
   * operation from a spawned task, or while one can run, from a gather member
   * in a definition without domains, or from the scenario while a gather
   * member can run, is a host defect: the arm ends as Infrastructure Error. So
   * is a wait inside an operation that would pass a sleeping member's wake-up.
   * A wait past 86,400,000 ms, or more than 4,096 waits in an arm, stop the arm.
   */
  sleep(ms: number): Promise<void> {
    return this.wait(ms);
  }
}

export interface OperationOptions {
  readonly agent?: string;
}

export interface ReadOptions<T> extends OperationOptions {
  /** Builds the value a replace fault returns from its label. */
  readonly replacement?: (value: string) => T;
}

export class Session {
  private readonly schedule: Schedule;
  private readonly events: Event[] = [];
  /** The facts the host reported (ADR 0026). */
  private readonly observed: Fact[] = [];
  private closed = false;
  private aborted = false;
  /** The call cap stopped the arm (R-SCHED-10), not the host (#77). */
  private cap = false;
  /** A cancelled request left its call owing an injection (#48). */
  private interrupted = false;
  private failure: { error: unknown } | null = null;
  private readonly lock = new Lock();
  private readonly children: Tracked[] = [];
  private readonly members: Tracked[] = [];
  /** Every signal this arm raised, by identity: only these may escape as an unhandled fault (R-OUT-6). */
  private readonly signals = new Set<Injected>();
  /** Members of a gather whose bodies may already run but are not yet in members. */
  private starting = 0;
  private readonly groups: Group[] = [];
  /**
   * The gathers running now, whose members can sleep on the clock; how many
   * waits on the clock the arm made; and the order of the wake-ups registered
   * so far, which breaks ties (ADR 0065).
   */
  private readonly active: Group[] = [];
  private waits = 0;
  private order = 0;
  /**
   * The stop with which the scenario's end cancels its unfinished work. A
   * member it ends was cancelled, as Python cancels its task, so its gather
   * does not abort the arm.
   */
  private joined: ExperimentStopped | null = null;
  /** Injections whose handler continued, by attempt and rule: the index of the inject event. */
  private readonly open = new Map<string, number>();
  /** The facts of each call, by the seq of its call event. */
  private readonly calls = new Map<number, Facts>();
  /**
   * The calls whose operation has not returned. A task spawned inside an
   * operation keeps its call, but names it in a fact only while it runs (#78).
   */
  private readonly running = new Set<number>();
  /** The requests late injections hold, in the order their calls were admitted (ADR 0064). */
  private readonly held: Late[] = [];
  private readonly controller = new AbortController();
  /**
   * @internal What an attached agent's request handler threw, for the row's
   * error in memory only: the harness records the failure as a missing answer.
   */
  blamed: unknown = undefined;

  constructor(
    private readonly plan: Experiment,
    private readonly registered: ReadonlyMap<string, Capability>,
    private readonly trial: number,
    enabled: boolean,
    private readonly stopRequested: () => boolean,
    private readonly interventions: ReadonlyMap<string, Intervention>,
  ) {
    this.schedule = new Schedule(plan, trial, enabled);
    this.transitions(this.schedule.opening());
  }

  private get context(): Scope {
    return SCOPES.getStore()?.scopes.get(this) ?? OUTSIDE;
  }

  /** Runs work in this session's scope, keeping every other session's and what an adapter carries. */
  private within<T>(scope: Scope, work: () => T): T {
    const store = SCOPES.getStore();
    const scopes = new Map(store?.scopes);
    scopes.set(this, scope);
    return SCOPES.run({ scopes, carried: store?.carried }, work);
  }

  /** Aborted when the arm stops, reaches its deadline or its caller cancels it. */
  get signal(): AbortSignal {
    return this.controller.signal;
  }

  get treatment(): boolean {
    return this.schedule.faults.length > 0;
  }

  /** The attempt the current operation belongs to: the seq of its call event, or null outside one. */
  get attempt(): number | null {
    return this.context.executing || null;
  }

  get number(): number {
    return this.trial;
  }

  /** @internal The definition this arm runs. */
  get experiment(): Experiment {
    return this.plan;
  }

  /** The run's seed. With number it lets a host seed a stand-in for a model or service. */
  get seed(): number {
    return this.plan.seed;
  }

  /** The arm's virtual clock (ADR 0030). */
  get clock(): Clock {
    return new Clock(this.schedule, (ms) => this.wait(ms));
  }

  /** Registered boundaries, for adapters that route framework calls. */
  get operations(): ReadonlyMap<string, Capability> {
    return new Map(this.registered);
  }

  /**
   * Run work beside the scenario. The scenario must await it before
   * returning; an unfinished or failed child makes the arm an Infrastructure Error.
   */
  spawn<T>(work: () => Promise<T>): Promise<T> {
    this.guard();
    if (this.children.length + this.members.length + this.starting >= 256) this.stop();
    const promise = this.within({ ...this.context, forked: true }, () =>
      Promise.resolve().then(work),
    );
    this.children.push(track(promise));
    return promise;
  }

  /**
   * Run works at once and return their results in order. Perturb chooses the
   * order of their operations: an operation starts only when every other
   * member waits for one or has finished, and the first member goes first.
   * defer makes an operation wait until the other members have finished.
   * Every member runs to its end; then the first member's exception, in member
   * order, is raised. A member cannot run another gather.
   */
  async gather<T>(...works: Array<() => Promise<T>>): Promise<T[]> {
    this.guard();
    if (this.context.member !== null) {
      throw this.fail(new Error("session.gather cannot run inside a member of a gather"));
    }
    if (this.children.length + this.members.length + this.starting + works.length > 256) this.stop();
    let settled: PromiseSettledResult<T>[];
    const group = new Group(works.length, (target) => this.wake(target));
    this.groups.push(group);
    this.active.push(group);
    try {
      // A member's body runs up to its first await inside map, so its slots are reserved first, as
      // .NET counts members before it starts them.
      this.starting += works.length;
      let tasks: Promise<T>[];
      try {
        tasks = works.map((work, index) =>
          this.within({ ...this.context, member: [group, index] }, async () => {
            try {
              return await work();
            } finally {
              group.finish(index);
            }
          }),
        );
      } finally {
        this.starting -= works.length;
      }
      this.members.push(...tasks.map(track));
      settled = await Promise.allSettled(tasks);
    } finally {
      this.active.splice(this.active.indexOf(group), 1);
    }
    if (
      this.aborted ||
      settled.some(
        (s) => s.status === "rejected" && s.reason instanceof ExperimentStopped && s.reason !== this.joined,
      )
    ) {
      this.aborted = true;
      throw new ExperimentStopped();
    }
    for (const outcome of settled) {
      if (outcome.status === "rejected") throw outcome.reason;
    }
    return settled.map((s) => (s as PromiseFulfilledResult<T>).value);
  }

  /** @internal Whether the running code is a member of a gather. */
  get gathered(): boolean {
    return this.context.member !== null;
  }

  /** @internal Open the gather of a port's batch of tool calls (ADR 0067). */
  assemble(size: number): Group {
    const group = new Group(size, (target) => this.wake(target));
    this.groups.push(group);
    this.active.push(group);
    return group;
  }

  /** @internal The last member of a batch's gather has finished. */
  disband(group: Group): void {
    this.active.splice(this.active.indexOf(group), 1);
  }

  /** @internal Run work as member position of group. */
  enlist<T>(group: Group, position: number, work: () => Promise<T>): Promise<T> {
    return this.within({ ...this.context, member: [group, position] }, work);
  }

  /** Abort the arm and raise ExperimentStopped. */
  stop(): never {
    this.halt();
    throw new ExperimentStopped();
  }

  private halt(): void {
    this.aborted = true;
    this.cancel();
  }

  /**
   * Stop the arm's waiting work, as cancelling its tasks does in Python: every
   * member waiting for its turn and every operation waiting for the lock
   * raises ExperimentStopped, and the session's signal aborts for host code.
   */
  private cancel(stopped = new ExperimentStopped()): void {
    for (const group of this.groups) group.halt(stopped);
    this.lock.halt(stopped);
    if (!this.controller.signal.aborted) this.controller.abort(stopped);
  }

  /**
   * @internal Latch a host or adapter defect: the arm ends as Infrastructure
   * Error even if a framework swallows the exception. `authored` is false for
   * an exception the host raised, whose message a summary must not print.
   */
  fail<E>(error: E, authored = true): E {
    if (authored) markAuthored(error);
    if (this.failure === null) this.failure = { error };
    return error;
  }

  private raise(kind: string): Injected {
    const signal = markAuthored(new Injected(kind));
    this.signals.add(signal);
    return signal;
  }

  /**
   * @internal Whether an exception that left the scenario is an unhandled
   * fault: a signal this arm raised, or an `AggregateError` whose leaves all
   * are (R-OUT-6). A signal the arm did not raise is the host's own error.
   */
  escaped(error: unknown): boolean {
    if (error instanceof AggregateError) {
      const leaves: unknown[] = Array.isArray(error.errors) ? error.errors : [];
      return leaves.length > 0 && leaves.every((e) => this.escaped(e));
    }
    return error instanceof Injected && this.signals.has(error);
  }

  /** @internal The number of events the arm has recorded: a v2 tape anchors a fact after them. */
  recorded(): number {
    return this.events.length;
  }

  /** @internal Whether an operation of the arm is running: what it changes may not be recorded yet. */
  busy(): boolean {
    return this.running.size > 0;
  }

  /** @internal The defect latched in this arm, if any. */
  latched(): { error: unknown } | null {
    return this.failure;
  }

  /** @internal Whether the call cap stopped this arm (#77). */
  capped(): boolean {
    return this.cap;
  }

  /** @internal The facts of each call the arm made, by the seq of its call event. */
  facts(): ReadonlyMap<number, Facts> {
    return this.calls;
  }

  /**
   * A label the record can hold. Refusing one is a host defect: a framework
   * that turned the error into a tool error would keep the call out of the
   * record, and the arm could pass.
   */
  private labelled(value: unknown): string {
    try {
      return label(value);
    } catch (error) {
      throw this.fail(error);
    }
  }

  /**
   * Work on an arm that has ended is a host defect: the call never runs, so a
   * framework that swallowed the error could let the arm pass.
   */
  private ended(): Error {
    return this.fail(new Error("Session ended; join all work before returning"));
  }

  /** @internal */
  guard(): void {
    if (this.closed) throw this.ended();
    if (this.aborted || killed() || this.stopRequested()) {
      this.halt();
      throw new ExperimentStopped();
    }
    if (this.interrupted) throw this.fail(new Error("A cancelled request ended the arm; it records no more work"));
  }

  /**
   * A request was cancelled while its call still owed an injection: a
   * selected rule not yet recorded, a custom handler that had not answered, or
   * a failure or replacement that a deferral held (#48). The record cannot
   * show what the call did, so the arm ends as Infrastructure Error and
   * records no more work. A cancellation of the arm itself, by its stop,
   * deadline or caller or when it ends, is not one.
   */
  private interrupt(): void {
    if (this.aborted || this.closed) return;
    this.interrupted = true;
    this.fail(new Error("A request was cancelled before its call recorded its selected injections"));
  }

  /** @internal */
  close(): readonly Event[] {
    this.closed = true;
    return [...this.events];
  }

  /** @internal Deadline or cancellation: stop the arm, allow a short grace period, then abandon it. */
  async expire(task: Promise<unknown>): Promise<void> {
    this.aborted = true;
    this.closed = true;
    this.halt();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const grace = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, 1000);
    });
    const running = [task, ...this.children.map((c) => c.promise), ...this.members.map((m) => m.promise)];
    await Promise.race([Promise.allSettled(running), grace]);
    clearTimeout(timer);
  }

  /** @internal The scenario returned or raised: join its managed work. */
  async finish(unhandled = false): Promise<readonly Event[]> {
    this.closed = true;
    const pendingChildren = this.children.filter((c) => !c.settled);
    const pendingMembers = this.members.filter((m) => !m.settled);
    // JavaScript cannot cancel a promise: unfinished work is stopped where it
    // waits on the session, and is joined, as Python and .NET join their
    // cancelled tasks; the arm's deadline bounds the join (#48).
    if (pendingChildren.length > 0 || pendingMembers.length > 0) {
      this.joined = new ExperimentStopped();
      this.cancel(this.joined);
      await Promise.allSettled([...pendingChildren, ...pendingMembers].map((t) => t.promise));
    }
    if (this.children.length > 0 || pendingMembers.length > 0) {
      if (this.aborted) throw new ExperimentStopped();
      if (!unhandled) {
        if (pendingMembers.length > 0) {
          throw new Error("Await session.gather before returning");
        }
        if (
          pendingChildren.length > 0 ||
          this.children.some((c) => c.failed && !this.escaped(c.error))
        ) {
          throw new Error("Await successful session children before returning");
        }
      }
    }
    if (this.lock.locked) {
      await this.lock.acquire();
      try {
        // An abort takes precedence over the unjoined work it interrupted.
        if (this.aborted || killed() || this.stopRequested()) throw new ExperimentStopped();
        if (!unhandled) throw new Error("Scenario returned with unjoined operations");
      } finally {
        this.lock.release();
      }
    }
    if (this.aborted || killed() || this.stopRequested()) throw new ExperimentStopped();
    return this.close();
  }

  private emit(
    kind: string,
    name: string,
    agent: string,
    rule = 0,
    call = 0,
    stop: boolean | null = null,
    exposure: string | null = null,
    gather = false,
  ): void {
    if (this.events.length >= 2048) this.stop();
    if (!this.schedule.atCommit) {
      call = 0;
      stop = null;
      exposure = null;
      gather = false;
    }
    this.events.push(
      new Event(
        this.events.length + 1,
        kind,
        name,
        agent,
        rule,
        call,
        stop,
        exposure,
        gather,
        this.plan.timed ? this.schedule.clock : null,
      ),
    );
  }

  /** Record the outages that began or ended (ADR 0030). */
  private transitions(made: readonly Transition[]): void {
    for (const [kind, idx] of made) {
      this.emit(kind, (this.schedule.faults[idx] as Fault).domain as string, "perturb", idx + 1);
    }
  }

  /**
   * Advance the arm's clock, recording each timed release on the way. Past the
   * clock's limit the arm stops. Passing the wake-up of a sleeping gather
   * member is a host defect: that member would wake late (ADR 0065).
   */
  private advance(ms: number): void {
    const target = this.schedule.clock + ms;
    if (target > CLOCK_LIMIT) this.stop();
    if (
      this.active.some((g) => {
        const wake = g.earliest();
        return wake !== null && wake < target;
      })
    ) {
      throw this.fail(new Error("A wait on the arm's clock would pass the wake-up of a sleeping gather member"));
    }
    this.wake(target);
  }

  /** Move the clock to target, recording the timed releases it passes at their own times. */
  private wake(target: number): void {
    for (let due = this.schedule.due(); due !== null && due[0] <= target; due = this.schedule.due()) {
      this.transitions([this.schedule.lapse(due[0], due[1])]);
    }
    this.schedule.clock = target;
  }

  /** A wake-up ms from now and the order it was registered in. One past the clock's limit stops the arm at once. */
  private wakeup(ms: number): [number, number] {
    const target = this.schedule.clock + ms;
    if (target > CLOCK_LIMIT) this.stop();
    this.order += 1;
    return [target, this.order];
  }

  private async wait(ms: number): Promise<void> {
    this.guard();
    if (typeof ms !== "number" || !Number.isInteger(ms) || ms < 0 || ms > CLOCK_LIMIT) {
      throw this.fail(new ValidationError(`Wait 0 to ${CLOCK_LIMIT} virtual milliseconds`));
    }
    this.waits += 1;
    if (this.waits > WAIT_LIMIT) this.stop();
    const scope = this.context;
    const member = scope.member;
    if (!scope.executing) {
      const spawned = scope.forked || this.children.some((t) => !t.settled);
      if (member !== null && this.plan.timed && !spawned) {
        // A member sleeps until every member waits: the group then wakes the
        // earliest (ADR 0065).
        await member[0].wait(member[1], "sleeping", null, this.wakeup(ms));
        this.guard();
        return;
      }
      // Outside an operation, other running work could record events before
      // or after the wait, so the time of its events would depend on timing.
      if (member !== null || spawned || this.members.some((t) => !t.settled)) {
        throw this.fail(
          new Error(
            "Wait on the arm's clock outside an operation only when no spawned task can run, " +
              "from a gather member only in a definition with domains, and from the scenario " +
              "only when no gather member can run",
          ),
        );
      }
    }
    this.advance(ms);
    await pause();
    this.guard();
  }

  private exposed(index: number, exposure: string): void {
    if (this.schedule.atCommit) {
      this.events[index] = (this.events[index] as Event).with({ exposure });
    }
  }

  /**
   * Report what a custom effect did after its handler returned continue:
   * applied if it changed what the agent received, false if it changed
   * nothing. An injection nobody reports stays unknown. Reporting an injection
   * that does not wait for a report is a host defect.
   */
  expose(attempt: number, rule: number, applied: boolean): void {
    this.guard();
    if (typeof applied !== "boolean") {
      throw this.fail(new TypeError("applied must be true or false"));
    }
    const key = `${attempt}:${rule}`;
    const index = this.open.get(key);
    if (index === undefined) {
      throw this.fail(
        new ValidationError(
          `No injection of rule ${rule} into attempt ${attempt} waits for its exposure`,
        ),
      );
    }
    this.open.delete(key);
    this.exposed(index, applied ? "applied" : "ineffective");
  }

  /**
   * expose unless the arm has ended, reached its deadline or is stopping: then
   * the report is dropped and the effect stays unknown.
   * @internal
   */
  tryExpose(attempt: number, rule: number, applied: boolean): boolean {
    if (this.closed) return false;
    if (this.aborted || killed() || this.stopRequested()) return false;
    this.expose(attempt, rule, applied);
    return true;
  }

  /** Record a state that rules (after) and checks can refer to. */
  mark(name: string, options: OperationOptions = {}): void {
    this.guard();
    this.emit("mark", this.labelled(name), this.labelled(options.agent ?? "agent"));
    this.transitions(this.schedule.marked(name));
  }

  /**
   * Record a diagnostic observation. Rules and checks ignore notes. A
   * provider_error identifies a failed provider turn in a recorded script.
   */
  note(name: string, options: OperationOptions = {}): void {
    this.guard();
    this.emit("note", this.labelled(name), this.labelled(options.agent ?? "agent"));
  }

  /**
   * Report a fact of the system of record, such as a posted hold or a complete
   * ledger, for the definition's fact checks (v3alpha1, ADR 0026). The record
   * anchors it after the events recorded so far and names the call whose
   * operation reports it, or none outside an operation.
   *
   * A definition without declared facts or a profile records none, so one
   * simulator serves v1 definitions too. A fact the definition does not allow
   * (an undeclared role, a slot outside its range, a second seal, a fact after
   * the seal that closes it, a fact the profile's evaluator refuses, or more
   * than 64 in an arm) is a host defect: the arm ends as
   * Infrastructure Error, even if a framework swallows the error.
   */
  observe(fact: Fact): void {
    this.guard();
    try {
      if (!(fact instanceof Fact) || fact.anchor !== 0 || fact.call !== 0) {
        throw new ValidationError("Report a Fact without an anchor or a call");
      }
      fact.validate();
      if (this.plan.facts.length === 0 && this.plan.profile === null) return;
      admit(this.plan, this.observed, fact);
    } catch (error) {
      throw this.fail(error);
    }
    const call = this.context.executing;
    this.observed.push(fact.anchored(this.events.length, this.running.has(call) ? call : 0));
  }

  /** @internal The facts the host reported so far. */
  reported(): readonly Fact[] {
    return [...this.observed];
  }

  /**
   * Observe a read. A replace fault skips action and returns
   * replacement(label), or the label itself without a replacement.
   */
  read<T>(
    name: string,
    action: () => Promise<T>,
    options: ReadOptions<T> = {},
  ): Promise<T | string> {
    return this.dispatch(name, options.agent ?? "agent", action, "read", options.replacement ?? null);
  }

  call<T>(name: string, action: () => Promise<T>, options: OperationOptions = {}): Promise<T> {
    return this.dispatch(name, options.agent ?? "agent", action, "call", null) as Promise<T>;
  }

  async write<T>(
    name: string,
    action: () => Promise<Receipt<T>>,
    options: OperationOptions = {},
  ): Promise<T> {
    const receipt = (await this.dispatch(name, options.agent ?? "agent", action, "write", null)) as Receipt<T>;
    return receipt.value;
  }

  /** Wrap an async function so that each call of it is the call operation name. */
  instrument<A extends unknown[], T>(
    name: string,
    fn: (...args: A) => Promise<T>,
    options: OperationOptions = {},
  ): (...args: A) => Promise<T> {
    return (...args: A) => this.call(name, () => fn(...args), options);
  }

  /**
   * @internal Dispatch an operation; a port adds the kinds its adapter offers
   * at the call and the request's own signal, which cancels the call with its
   * reason.
   */
  async dispatch<T>(
    name: string,
    agent: string,
    action: () => Promise<T>,
    capability: Capability,
    replacement: ((value: string) => T) | null,
    offers: ReadonlySet<string> = new Set(),
    request: AbortSignal | null = null,
  ): Promise<T | string> {
    this.labelled(agent);
    const registered = this.registered.get(name);
    if (registered !== capability) {
      throw this.fail(
        new ValidationError(
          registered === undefined
            ? `Operation '${name}' is not registered; add it to run(operations) as ${capability}`
            : `Operation '${name}' is registered as ${registered}; call ` +
                `session.${registered}() for it, not session.${capability}()`,
        ),
      );
    }
    const context = this.context;
    if (context.executing) {
      throw this.fail(new Error(`Operation '${name}' was called inside another operation`));
    }
    request?.throwIfAborted();
    const member = context.member;
    if (member !== null) {
      const [group, index] = member;
      if (group.state[index] !== "running" || group.busy[index]) {
        throw this.fail(new Error("A member of session.gather runs one operation at a time"));
      }
      group.busy[index] = true;
    }
    try {
      if (member !== null) await member[0].wait(member[1], "waiting", request);
      await this.lock.acquire(request);
      const held = { value: true };
      try {
        return await this.admitted(name, agent, action, capability, replacement, member, held, offers, request);
      } finally {
        if (held.value) this.lock.release();
      }
    } finally {
      if (member !== null) member[0].busy[member[1]] = false;
    }
  }

  /**
   * Let the other members of the group go first, releasing the lock so that
   * they can. Outside a gather, and in one whose other members have all
   * finished, the call keeps the lock, so that a spawned task cannot go first
   * either (R-GATHER-2, #106). The deferral is applied when any event but a note was recorded
   * while it waited: a mark or an event of another call, an unknown effect
   * included. Notes never count, so observing cannot change exposure; a
   * transition counts through the mark or call that caused it.
   */
  private async defer(
    member: readonly [Group, number] | null,
    held: { value: boolean },
    deferrals: readonly number[],
    request: AbortSignal | null,
  ): Promise<void> {
    if (member === null || deferrals.length === 0 || member[0].alone(member[1])) return;
    this.lock.release();
    held.value = false;
    const start = this.events.length;
    try {
      await member[0].wait(member[1], "deferred", request);
      await this.lock.acquire(request);
      held.value = true;
    } finally {
      // A cancelled request ends its call here, as the deferral has held it so far (#48).
      if (
        this.events
          .slice(start)
          .some((e) => e.kind !== "note" && e.kind !== "outage" && e.kind !== "release")
      ) {
        for (const index of deferrals) this.exposed(index, "applied");
      }
    }
    this.guard();
  }

  /**
   * A delay at a call of a gather member in a definition with domains: the
   * call sleeps on the arm's clock, releasing the lock so that the other
   * members can run until it wakes (ADR 0065).
   */
  private async park(
    member: readonly [Group, number],
    held: { value: boolean },
    ms: number,
    request: AbortSignal | null,
  ): Promise<void> {
    const wake = this.wakeup(ms);
    this.lock.release();
    held.value = false;
    await member[0].wait(member[1], "sleeping", request, wake);
    await this.lock.acquire(request);
    held.value = true;
    this.guard();
  }

  /**
   * Before a call is admitted: count it for every held late request and
   * complete those it makes due, in the order their calls were admitted. A
   * request timed by ms is due once the clock has reached its time.
   */
  private async due(request: AbortSignal | null): Promise<void> {
    const clock = this.schedule.clock;
    const due: Late[] = [];
    for (const item of this.held) {
      if (item.remaining !== null) {
        item.remaining -= 1;
        if (item.remaining === 0) due.push(item);
      } else if (item.due !== null && item.due <= clock) {
        due.push(item);
      }
    }
    for (const item of due) {
      this.held.splice(this.held.indexOf(item), 1);
      await this.complete(item, request);
    }
  }

  /**
   * Run a held request once, under the operation lock, as the call it belongs
   * to, and record what it did. Its injection is then applied. Its reply and
   * its error reach nobody: the agent saw a timeout long ago.
   */
  private async complete(item: Late, request: AbortSignal | null): Promise<void> {
    this.emit("complete", item.name, item.agent, item.rule, item.call);
    this.exposed(item.injection, "applied");
    await this.within({ ...this.context, executing: item.call }, async () => {
      this.running.add(item.call);
      try {
        let result: unknown;
        try {
          result = await item.action();
        } catch (error) {
          if (error instanceof ExperimentStopped) throw error;
          if (request?.aborted === true && error === request.reason) {
            // The record cannot show what the request did.
            if (!(this.aborted || this.closed)) {
              this.interrupted = true;
              this.fail(new Error("A request was cancelled while a late request completed"));
            }
            throw error;
          }
          // Nobody can receive the error, so the record could not show what
          // the request did: a host defect.
          this.fail(error, false);
          throw error;
        }
        if (
          !(result instanceof Receipt) ||
          !(result.committed === null || typeof result.committed === "boolean") ||
          !(result.error === undefined || result.error instanceof Error)
        ) {
          throw this.fail(
            new TypeError(`The action for write '${item.name}' must return new Receipt(value, committed)`),
          );
        }
        if (result.committed === null) {
          this.emit("unknown", item.name, item.agent, 0, item.call);
        } else if (result.committed) {
          this.emit("commit", item.name, item.agent, 0, item.call);
          (this.calls.get(item.call) as Facts).committed = true;
        }
      } finally {
        this.running.delete(item.call);
      }
    });
  }

  /**
   * Complete every request that a late injection still holds, in the order
   * their calls were admitted (perturb.dev/v3alpha1, ADR 0064). Call it when
   * the agent has finished and before measuring: a request that never
   * completes leaves its injection ineffective, so the arm is Not Exercised.
   * It does nothing when nothing is held. Calling it inside an operation, or
   * while a spawned task or a gather member can run, is a host defect: the arm
   * ends as Infrastructure Error.
   */
  async settle(): Promise<void> {
    this.guard();
    const scope = this.context;
    if (
      scope.executing ||
      scope.member !== null ||
      scope.forked ||
      [...this.children, ...this.members].some((t) => !t.settled)
    ) {
      throw this.fail(
        new Error("Settle outside an operation, when no spawned task or gather member can run"),
      );
    }
    await this.lock.acquire();
    try {
      while (this.held.length > 0) await this.complete(this.held.shift() as Late, null);
    } finally {
      this.lock.release();
    }
  }

  private async admitted<T>(
    name: string,
    agent: string,
    action: () => Promise<T>,
    capability: Capability,
    replacement: ((value: string) => T) | null,
    member: readonly [Group, number] | null,
    held: { value: boolean },
    offers: ReadonlySet<string>,
    request: AbortSignal | null,
  ): Promise<T | string> {
    this.guard();
    if (this.schedule.calls >= this.plan.maxCalls || this.events.length > 2028) {
      this.cap = true;
      this.stop();
    }
    if (this.held.length > 0) {
      // The late requests due at this call complete before it, and before the
      // outage transitions of its window.
      await this.due(request);
      if (this.events.length > 2028) {
        this.cap = true;
        this.stop();
      }
    }
    this.transitions(this.schedule.entering());
    const call = this.events.length + 1;
    return this.within({ ...this.context, executing: call }, async () => {
      this.running.add(call);
      try {
        const facts = new Facts(
          member !== null && member[0].size > 1,
          new Set([...offers].filter((k) => this.interventions.has(k))),
        );
        this.emit("call", name, label(agent), 0, 0, null, null, facts.concurrent);
        this.calls.set(this.events.length, facts);
        const rules = this.schedule.enter(name, agent);
        // A call into a domain that is down fails before any rule acts.
        const down = this.schedule.covering(name);
        if (down !== null) {
          this.schedule.hits[down] = (this.schedule.hits[down] ?? 0) + 1;
          this.emit("inject", "outage", agent, down + 1, call, true, "applied");
          this.transitions(this.schedule.struck(down));
          throw this.raise("outage");
        }
        // A deferral waits after every injection of the call, right before the
        // call ends: its action, its replacement or its injected failure.
        const deferrals: number[] = [];
        // Whether a cancelled request would leave the call owing an injection (#48).
        let owed = false;
        // The redeliver injection whose action runs twice (ADR 0066).
        let again: number | null = null;
        try {
          for (const [position, [idx, f]] of rules.entries()) {
            if (f.kind === "response_loss") continue;
            const later = rules.slice(position + 1).some(([, g]) => g.kind !== "response_loss");
            this.schedule.hits[idx] = (this.schedule.hits[idx] ?? 0) + 1;
            const custom = f.kind !== "defer" && this.interventions.has(f.kind);
            // A custom effect ends the call unless its handler says continue. A
            // deferral changes nothing until another call goes first, a late
            // request until it completes and a redelivery until the second
            // delivery runs; a custom effect is unknown until it fails or an
            // adapter reports.
            this.emit(
              "inject",
              f.kind,
              agent,
              idx + 1,
              call,
              f.kind !== "delay" && f.kind !== "defer" && f.kind !== "redeliver",
              f.kind === "defer" || f.kind === "late" || f.kind === "redeliver"
                ? "ineffective"
                : custom
                  ? "unknown"
                  : "applied",
            );
            const injection = this.events.length - 1;
            if (f.kind === "defer") {
              deferrals.push(injection);
            } else if (f.kind === "late") {
              // The request goes on without the agent: the engine keeps the
              // action, and the agent sees a timeout.
              owed = true;
              this.held.push({
                call,
                rule: idx + 1,
                name,
                agent,
                action,
                remaining: f.calls,
                due: f.ms === null ? null : this.schedule.clock + f.ms,
                injection,
              });
              // A gather delay can put an earlier call's injection last.
              if ((this.held.at(-2)?.call ?? 0) > call) this.held.sort((a, b) => a.call - b.call);
              await this.defer(member, held, deferrals, request);
              request?.throwIfAborted();
              throw this.raise("timeout");
            } else if (f.kind === "redeliver") {
              // The action runs twice once the call's other effects have acted
              // (ADR 0066).
              again = injection;
            } else if (custom) {
              const handler = this.interventions.get(f.kind) as Intervention;
              const context = new FaultContext(f, this.trial, idx + 1, this.schedule.calls, agent, call);
              owed = true;
              let effect: unknown;
              try {
                effect = await abortable(Promise.resolve(handler(context)), request);
              } catch (error) {
                // A cancelled request is no defect of the handler.
                if (!(request?.aborted === true && error === request.reason)) this.fail(error, false);
                throw error;
              }
              if (effect === "fail") {
                this.exposed(injection, "applied");
                await this.defer(member, held, deferrals, request);
                request?.throwIfAborted();
                throw this.raise(f.kind);
              }
              if (effect !== "continue") {
                // The message never quotes what the handler returned, which can be a payload.
                throw this.fail(new ValidationError(`The handler for '${f.kind}' must return 'continue' or 'fail'`));
              }
              if (this.schedule.atCommit) {
                this.events[injection] = (this.events[injection] as Event).with({ stop: false });
              }
              this.open.set(`${call}:${idx + 1}`, injection);
            } else if (f.ms !== null) {
              owed = later;
              if (this.plan.timed && facts.concurrent && member !== null) {
                // The call waits on the clock while the other members run (ADR 0065).
                await this.park(member, held, f.ms, request);
              } else {
                this.advance(f.ms);
                if (this.plan.timed) await pause();
                else await sleep(f.ms, this.signal, request);
              }
            } else if (f.value !== null) {
              owed = true;
              await this.defer(member, held, deferrals, request);
              request?.throwIfAborted();
              if (replacement === null) return f.value;
              try {
                return replacement(f.value);
              } catch (error) {
                if (!(error instanceof Unchanged)) {
                  this.fail(error, false);
                  throw error;
                }
                if (this.plan.apiVersion !== V3) {
                  throw this.fail(new ValidationError(`Unchanged needs apiVersion ${V3}`));
                }
              }
              // The replacement changed nothing: the call goes on to its later
              // rules and its read, and its deferrals have waited (ADR 0073).
              this.events[injection] = (this.events[injection] as Event).with({
                stop: false,
                exposure: "ineffective",
              });
              deferrals.length = 0;
            } else {
              owed = true;
              await this.defer(member, held, deferrals, request);
              request?.throwIfAborted();
              throw this.raise(f.kind);
            }
            this.guard();
            request?.throwIfAborted();
          }
          owed = false;
          if (deferrals.length > 0) await this.defer(member, held, deferrals, request);
          request?.throwIfAborted();
        } catch (error) {
          if (owed && request?.aborted === true && error === request.reason) this.interrupt();
          throw error;
        }
        const result = await action();
        if (capability === "write") {
          if (
            !(result instanceof Receipt) ||
            !(result.committed === null || typeof result.committed === "boolean") ||
            !(result.error === undefined || result.error instanceof Error)
          ) {
            throw this.fail(
              new TypeError(`The action for write '${name}' must return new Receipt(value, committed)`),
            );
          }
          // A v1 record cannot say what a failed write did.
          if (result.error !== undefined && this.plan.apiVersion !== V3) throw result.error;
          // Both deliveries run before either is recorded (ADR 0066).
          const copy = again !== null ? await this.redeliver(name, action, again, request) : null;
          if (result.committed === null) {
            if (this.plan.apiVersion !== V3) {
              throw this.fail(
                new ValidationError(`Receipt.unknown for write '${name}' needs apiVersion ${V3}`),
              );
            }
            this.emit("unknown", name, agent, 0, call);
          } else if (result.committed) {
            this.emit("commit", name, agent, 0, call);
            facts.committed = true;
          }
          if (copy !== null) this.redelivered(name, agent, call, copy, facts);
          if (facts.committed) {
            // The reply is lost after the last delivery when one committed.
            const lost = this.schedule.lost(rules);
            if (lost !== null) {
              this.schedule.hits[lost] = (this.schedule.hits[lost] ?? 0) + 1;
              this.emit("inject", "response_loss", agent, lost + 1, call, true, "applied");
              throw this.raise("response_loss");
            }
          }
          if (result.error !== undefined) throw result.error;
        }
        return result;
      } finally {
        this.running.delete(call);
      }
    });
  }

  /**
   * Deliver a write's request a second time, right after the first (ADR
   * 0066). The redelivery is applied once its action runs. The agent gets the
   * first result, so the second's exception, or its error, is dropped; its
   * receipt, if any, is what it did.
   */
  private async redeliver(
    name: string,
    action: () => Promise<unknown>,
    injection: number,
    request: AbortSignal | null,
  ): Promise<Receipt<unknown> | null> {
    this.exposed(injection, "applied");
    let copy: unknown;
    try {
      copy = await action();
    } catch (error) {
      if (error instanceof ExperimentStopped) throw error;
      if (request?.aborted === true && error === request.reason) throw error;
      this.guard();
      return null;
    }
    this.guard();
    if (!(copy instanceof Receipt) || !(copy.committed === null || typeof copy.committed === "boolean")) {
      throw this.fail(
        new TypeError(
          `The action for write '${name}' must return new Receipt(value, committed), each time it is delivered`,
        ),
      );
    }
    return copy;
  }

  /** Record what the second delivery did, after the first. */
  private redelivered(name: string, agent: string, call: number, copy: Receipt<unknown>, facts: Facts): void {
    if (copy.committed === null) {
      this.emit("unknown", name, agent, 0, call);
    } else if (copy.committed) {
      this.emit("commit", name, agent, 0, call);
      facts.committed = true;
    }
  }
}

/**
 * A port's call or write: the custom kinds its adapter can apply there, and
 * the request's own signal, which cancels the call with its reason.
 */
export interface PortOptions extends OperationOptions {
  readonly offers?: Iterable<string>;
  readonly signal?: AbortSignal | null;
}

/**
 * A port's read: the custom kinds its adapter can apply there, and the
 * request's own signal, which cancels the call with its reason.
 */
export interface PortReadOptions<T> extends ReadOptions<T> {
  readonly offers?: Iterable<string>;
  readonly signal?: AbortSignal | null;
}

/**
 * The session as an adapter drives it. A scenario calls session.read, call
 * and write; an adapter that turns a framework's traffic into operations uses
 * a port instead, which adds what only an adapter knows: offers, the custom
 * kinds it can apply at that call, for exploration to try there; defect,
 * which ends the arm as Infrastructure Error even if a framework swallows the
 * error; and expose, its report of what a continued effect did. A kind no
 * handler is registered for is dropped at the call, as the adapter cannot
 * apply it in this experiment.
 */
export class Port {
  private readonly session: Session;
  /** The open batches of this port's model answers, by turn (ADR 0067). */
  private readonly batches = new Map<number, Batch>();

  constructor(session: Session) {
    if (!(session instanceof Session)) throw new TypeError("A port drives a Session");
    this.session = session;
  }

  /** The registered operations and their capabilities. */
  get operations(): ReadonlyMap<string, Capability> {
    return this.session.operations;
  }

  private offers(offers: Iterable<string> | undefined): ReadonlySet<string> {
    if (typeof offers === "string") {
      throw this.defect(new TypeError("offers is a collection of fault kinds"));
    }
    return new Set(offers ?? []);
  }

  /** session.read, offering options.offers at this call. */
  read<T>(name: string, action: () => Promise<T>, options: PortReadOptions<T> = {}): Promise<T | string> {
    const offers = this.offers(options.offers);
    return this.session.dispatch(
      name,
      options.agent ?? "agent",
      action,
      "read",
      options.replacement ?? null,
      offers,
      options.signal ?? null,
    );
  }

  /** session.call, offering options.offers at this call. */
  call<T>(name: string, action: () => Promise<T>, options: PortOptions = {}): Promise<T> {
    const offers = this.offers(options.offers);
    return this.session.dispatch(
      name,
      options.agent ?? "agent",
      action,
      "call",
      null,
      offers,
      options.signal ?? null,
    ) as Promise<T>;
  }

  /** session.write, offering options.offers at this call. */
  async write<T>(name: string, action: () => Promise<Receipt<T>>, options: PortOptions = {}): Promise<T> {
    const offers = this.offers(options.offers);
    const receipt = (await this.session.dispatch(
      name,
      options.agent ?? "agent",
      action,
      "write",
      null,
      offers,
      options.signal ?? null,
    )) as Receipt<T>;
    return receipt.value;
  }

  /**
   * Run work, the adapter's call of tool call index of the count that the
   * model asked for in its answer turn, as a member of one gather with the
   * other calls of that answer that the framework runs at once (ADR 0067).
   * turn numbers the answers this port sees, from 0; index is the call's place
   * among the count calls of the answer that the adapter routes, from 0.
   *
   * The first call to arrive opens the answer's batch. The batch starts when
   * count calls have arrived, or when no call arrived during two turns of the
   * event loop; a call that never arrives is left out. Then each call that
   * arrived runs work: two or more run as the members of one gather, in index
   * order, as session.gather runs its members, and their calls record gather;
   * a call alone, a call that arrives after its batch started and a call with
   * count 1 run work as an ordinary call. Inside a member of a gather, work
   * runs as it is. options.signal takes a call that still waits out of its
   * batch, with its reason. A turn, index or count out of range, a count that
   * differs from the one the batch opened with, and an index that arrives
   * twice are adapter defects.
   */
  async member<T>(
    turn: number,
    index: number,
    count: number,
    work: () => Promise<T>,
    options: { readonly signal?: AbortSignal | null } = {},
  ): Promise<T> {
    const session = this.session;
    session.guard();
    const limits: ReadonlyArray<readonly [string, unknown, number]> = [
      ["turn", turn, 2 ** 31 - 1],
      ["count", count, 256],
      ["index", index, (Number.isInteger(count) ? count : 1) - 1],
    ];
    for (const [name, value, top] of limits) {
      const low = name === "count" ? 1 : 0;
      if (typeof value !== "number" || !Number.isInteger(value)) {
        throw this.defect(new TypeError(`A tool call's ${name} is an integer`));
      }
      if (value < low || value > top) {
        throw this.defect(new ValidationError(`A tool call's ${name} is ${low} to ${top}, not ${value}`));
      }
    }
    const request = options.signal ?? null;
    request?.throwIfAborted();
    if (count === 1 || session.gathered) return await work();
    let batch = this.batches.get(turn);
    if (batch === undefined) {
      batch = new Batch(count);
      this.batches.set(turn, batch);
    } else if (batch.count !== count) {
      throw this.defect(new ValidationError(`Turn ${turn} has ${batch.count} tool calls, not ${count}`));
    }
    // The batch started without this call, which runs alone.
    if (batch.started) return await work();
    if (batch.arrived.has(index)) {
      throw this.defect(new ValidationError(`Tool call ${index} of turn ${turn} arrived twice`));
    }
    batch.arrived.add(index);
    try {
      while (!batch.started) {
        const seen = batch.arrived.size;
        if (seen === batch.count) {
          this.start(batch);
          break;
        }
        await turnOf(request);
        await turnOf(request);
        if (!batch.started && batch.arrived.size === seen) this.start(batch);
      }
    } catch (error) {
      if (batch.started) {
        this.finish(turn, batch, index);
      } else {
        batch.arrived.delete(index);
        if (batch.arrived.size === 0 && this.batches.get(turn) === batch) this.batches.delete(turn);
      }
      throw error;
    }
    const group = batch.group;
    try {
      if (group === null) return await work();
      return await session.enlist(group, batch.positions.get(index) as number, work);
    } finally {
      this.finish(turn, batch, index);
    }
  }

  private start(batch: Batch): void {
    batch.started = true;
    const order = [...batch.arrived].sort((a, b) => a - b);
    batch.running = order.length;
    if (order.length > 1) {
      batch.group = this.session.assemble(order.length);
      batch.positions = new Map(order.map((index, n) => [index, n]));
    }
  }

  private finish(turn: number, batch: Batch, index: number): void {
    if (batch.group !== null) batch.group.finish(batch.positions.get(index) as number);
    batch.running -= 1;
    if (batch.running === 0) {
      if (batch.group !== null) this.session.disband(batch.group);
      if (this.batches.get(turn) === batch) this.batches.delete(turn);
    }
  }

  /**
   * Latch an adapter or host defect and return error to throw: the arm ends
   * as Infrastructure Error even if a framework swallows it. A summary names
   * its type and not its message, which can hold a payload.
   */
  defect<E>(error: E): E {
    return this.session.fail(error, false);
  }

  /** session.expose: what a continued effect did. */
  expose(attempt: number, rule: number, applied: boolean): void {
    this.session.expose(attempt, rule, applied);
  }

  /**
   * expose for a report that can come after the arm ended, such as whether the
   * client read a response body: once the arm has ended, reached its deadline
   * or is stopping, the report is dropped, the effect stays unknown and the
   * result is false. Otherwise it reports as expose does and returns true.
   */
  tryExpose(attempt: number, rule: number, applied: boolean): boolean {
    return this.session.tryExpose(attempt, rule, applied);
  }

  /** session.note: a diagnostic observation that no rule or check reads. */
  note(name: string, options: OperationOptions = {}): void {
    this.session.note(name, options);
  }
}

function check(c: Check, events: readonly Event[], metrics: Metrics, treatment: boolean): boolean | null {
  // A goal judges the controls only: a treatment neither breaks nor misses it (ADR 0053).
  if (c.arm === "control" && treatment) return true;
  if (c.kind === "agrees" || c.kind === "changed") {
    if (c.metric === null || c.reference === null) {
      throw new ValidationError("Metric relations require a metric and reference");
    }
    if (!metrics.has(c.metric) || !metrics.has(c.reference)) return null;
    const equal = metrics.get(c.metric) === metrics.get(c.reference);
    if (c.kind === "changed" && treatment) return equal ? null : true;
    return equal;
  }
  if (c.kind === "calls") {
    // Every call the arm recorded counts, also one that a fault or an outage
    // ended; the call that the cap refused was never recorded.
    return callsMade(c, events) <= (c.max ?? 0);
  }
  if (c.kind === "committed") {
    // The metric names the attempt that changed state: a commit's call, or 0
    // when no call committed the operation. A call whose effect is unknown
    // leaves the answer open unless the metric names a commit.
    if (c.metric === null || !metrics.has(c.metric)) return null;
    const calls = new Set(events.filter((e) => e.kind === "commit" && e.name === c.operation).map((e) => e.call));
    const unknown = new Set(events.filter((e) => e.kind === "unknown" && e.name === c.operation).map((e) => e.call));
    const value = metrics.get(c.metric) as number;
    if (calls.has(value)) return true;
    if (unknown.has(value)) return null;
    if (value) return false;
    return unknown.size > 0 && calls.size === 0 ? null : calls.size === 0;
  }
  if (c.metric !== null && c.limit !== null) {
    if (!metrics.has(c.metric)) return null;
    const value = metrics.get(c.metric) as number;
    return c.kind === "max" ? value <= c.limit : value >= c.limit;
  }
  // Notes are diagnostics: they neither satisfy a check nor use up a window.
  const marks = events.filter((e) => e.kind !== "note").map((e) => (e.kind === "mark" ? e.name : ""));
  if (c.kind === "require") return marks.includes(c.event as string);
  let ready = false;
  for (let pos = 0; pos < marks.length; pos += 1) {
    const mark = marks[pos];
    if (mark === c.event) {
      if (c.kind === "before" && !ready) return false;
      if (c.steps !== null && !marks.slice(pos + 1, pos + 1 + c.steps).includes(c.then as string)) {
        return false;
      }
    }
    if (mark === c.prior) ready = true;
    if (mark === c.reset) ready = false;
  }
  return true;
}

/** The calls of a calls check's operation that events recorded, by its agent if it names one (#77). */
export function callsMade(c: Check, events: readonly Event[]): number {
  return events.filter(
    (e) => e.kind === "call" && e.name === c.operation && (c.agent === null || e.agent === c.agent),
  ).length;
}

/**
 * The check-N issues of the calls checks that events break, in order: what an
 * arm that the call cap stopped shows (#77).
 */
export function exhausted(plan: Experiment, events: readonly Event[]): string[] {
  return plan.checks.flatMap((c, index) =>
    c.kind === "calls" && !check(c, events, new Map(), false) ? [`check-${index + 1}`] : [],
  );
}

/**
 * Where a host reports the facts of one arm. `new Tape(session)` reports each
 * fact to the arm's row, as `session.observe` does, for a definition that
 * names a profile: the profile's evaluator decides its attested checks over
 * them (ADR 0028). An adapter that takes a tape serves any host.
 */
export class Tape {
  constructor(private readonly session: Session) {}

  add(fact: Fact): void {
    this.session.observe(fact);
  }
}

/**
 * @internal A real provider error consumes a turn (null); an injection that
 * ended the request does not. Either closes the preceding group. v1 has no
 * stop field, so the reader supplies the calls it reconstructed as stopped.
 */
export function modelTurns(
  events: readonly Event[],
  operation: string,
  stopped: ReadonlySet<number> = new Set(events.filter((e) => e.stop).map((e) => e.call)),
): (Event[] | null)[] {
  const turns: (Event[] | null)[] = [];
  let tools: Event[] | null = null;
  for (const event of events) {
    if (event.kind === "call") {
      if (event.name === operation) {
        if (tools !== null) turns.push(tools);
        tools = stopped.has(event.seq) ? null : [];
      } else {
        tools?.push(event);
      }
    } else if (tools !== null && event.kind === "note" && event.name === "provider_error") {
      turns.push(null);
      tools = null;
    }
  }
  if (tools !== null) turns.push(tools);
  return turns;
}

function diverged(script: RecordedScript, events: readonly Event[], treatment: boolean): boolean {
  const turns = modelTurns(events, script.operation);
  const recorded = script[treatment ? "treatment" : "control"];
  if (turns.length > recorded.length) return true;
  // Only a request for the next turn requires the previous tools. Sorting
  // both sides for an unordered turn preserves repeated calls.
  for (const [i, tools] of turns.entries()) {
    const expected = recorded[i]!;
    if ("error" in expected) {
      if (tools !== null) return true;
      continue;
    }
    if (tools === null) return true;
    if (i + 1 === turns.length) break;
    const observed = tools.map((e) => e.name);
    const names = "unordered" in expected ? expected.unordered : expected;
    if ("unordered" in expected) observed.sort();
    let matched = 0;
    for (const name of observed) {
      if (names[matched] === name) matched += 1;
    }
    if (matched !== names.length) return true;
  }
  return false;
}

export interface EvaluateOptions {
  readonly treatment: boolean;
  readonly trial?: number;
  /** Without evaluators (a record reader), evaluator checks are skipped. */
  readonly evaluators?: ReadonlyMap<string, Evaluator> | null;
  /** The facts the fact checks decide over (ADR 0026). */
  readonly facts?: readonly Fact[];
  /** The facts of the same trial's control, which a profile's treatment is judged against (ADR 0028). */
  readonly control?: readonly Fact[] | null;
}

/**
 * Judge one arm. Without evaluators (a record reader), evaluator checks are
 * skipped: their recorded verdicts are attested by the host that ran them.
 * Fact checks decide over the arm's facts (ADR 0026), and a profile's attested
 * checks also over the facts of the same trial's control when the arm is a
 * treatment (ADR 0028).
 */
export function evaluate(
  plan: Experiment,
  events: readonly Event[],
  metrics: Metrics,
  options: EvaluateOptions,
): [Outcome, string[]] {
  const issues: string[] = [];
  const facts = options.facts ?? [];
  const observation = new Observation(options.trial ?? 1, options.treatment, events, new Map(metrics), facts);
  const decisions = decide(plan, facts, options.treatment ? (options.control ?? null) : null, events).values();
  const verdicts: (boolean | null)[] = [];
  plan.checks.forEach((c, index) => {
    const n = index + 1;
    let result: boolean | null;
    if (DECIDED.has(c.kind)) {
      result = (decisions.next().value as Decision).passed;
    } else if (c.kind !== "evaluator") {
      result = check(c, events, metrics, options.treatment);
    } else if (options.evaluators === undefined || options.evaluators === null) {
      return;
    } else {
      const judged: unknown = (options.evaluators.get(String(c.name)) as Evaluator)(observation);
      if (judged !== null && judged !== undefined && typeof judged !== "boolean") {
        throw new TypeError(
          `Evaluator '${c.name}' must return true, false or null, not ${typeof judged}`,
        );
      }
      result = judged ?? null;
    }
    verdicts.push(result);
    if (result === false) issues.push(`check-${n}`);
    else if (result === null) issues.push(`missing-${n}`);
  });
  if (options.treatment) {
    // A rule that never fired is missed. In perturb.dev/v3alpha1 a rule that
    // fired but never applied is unexposed. v1 records carry no exposure.
    const hits = new Set(events.filter((e) => e.kind === "inject").map((e) => e.rule));
    const applied = new Set(
      events
        .filter((e) => e.kind === "inject" && (e.exposure === null || e.exposure === "applied"))
        .map((e) => e.rule),
    );
    for (let n = 1; n <= plan.faults.length; n += 1) {
      if (!hits.has(n)) issues.push(`miss-${n}`);
      else if (!applied.has(n)) issues.push(`unexposed-${n}`);
    }
  }
  const mismatch = plan.script !== null && diverged(plan.script, events, options.treatment);
  if (mismatch) issues.push("diverged");
  if (verdicts.includes(false)) return ["Failed", issues];
  if (verdicts.includes(null) || mismatch) return ["Inconclusive", issues];
  return [issues.length > 0 ? "Not Exercised" : "Passed", issues];
}

/** The scenario and the joining of its managed work, under one deadline. */
async function execute(scenario: Scenario, session: Session): Promise<[unknown, readonly Event[]]> {
  let observed: unknown;
  try {
    observed = await scenario(session);
  } catch (error) {
    // Join the managed work, but keep the scenario's own exception: a join
    // error in its place would hide the cause. An abort still wins.
    try {
      await session.finish(session.escaped(error));
    } catch (join) {
      if (join instanceof ExperimentStopped) throw join;
    }
    throw error;
  }
  return [observed, await session.finish()];
}

function entries(observed: unknown): [unknown, unknown][] {
  if (observed instanceof Map) return [...observed.entries()];
  if (isObject(observed)) return Object.entries(observed);
  throw new TypeError("A scenario returns its metrics as an object or a Map of integers");
}

function toMap<V>(value: ReadonlyMap<string, V> | Readonly<Record<string, V>> | undefined, what: string): Map<string, V> {
  if (value === undefined) return new Map();
  if (value instanceof Map) return new Map(value);
  if (isObject(value)) return new Map(Object.entries(value) as [string, V][]);
  throw new TypeError(`Pass ${what} as an object or a Map`);
}

export interface RunOptions {
  readonly target: string;
  readonly operations: ReadonlyMap<string, Capability> | Readonly<Record<string, Capability>>;
  readonly variant?: string;
  /** Polled before each step of the arm; true stops it as Aborted. */
  readonly stop?: () => boolean;
  readonly evaluators?: ReadonlyMap<string, Evaluator> | Readonly<Record<string, Evaluator>>;
  readonly interventions?: ReadonlyMap<string, Intervention> | Readonly<Record<string, Intervention>>;
  readonly manifest?: Readonly<Record<string, string>>;
  /** Cancels the run: the current arm stops and run rejects with the signal's reason. */
  readonly signal?: AbortSignal;
  /**
   * The recorded script that the host's offline model replays, such as a
   * RecordedModel from `perturb-agents/scripted`. It must equal the
   * definition's script, and a definition without one takes none.
   */
  readonly recorded?: RecordedScript | null;
}

/** @internal The perturb.* manifest entries every record carries. */
export function environment(): Record<string, string> {
  const system = process.platform;
  return {
    "perturb.sdk": "typescript",
    "perturb.version": SDK_VERSION,
    "perturb.runtime": `Node.js ${process.versions.node}`,
    "perturb.os":
      system === "win32" ? "windows" : system === "darwin" ? "macos" : system || "unknown",
  };
}

type Settled = { ok: true; value: [unknown, readonly Event[]] } | { ok: false; error: unknown };

/** Run paired control and treatment arms of plan against scenario. */
export async function run(plan: Experiment, scenario: Scenario, options: RunOptions): Promise<Run> {
  return runArms(plan, scenario, options, null);
}

/** @internal The built-in scenarios answer from their own scripts, never from a recorded one. */
export function requireRunnable(plan: Experiment): void {
  if (plan.script !== null) throw new ValidationError("Built-in scenarios cannot run a recorded script");
}

/** A recorded turn as one comparable text, whatever the key order of the object that states it. */
function turnKey(turn: RecordedTurn): string {
  if ("error" in turn) return JSON.stringify(["error", turn.error]);
  return "unordered" in turn ? JSON.stringify(["unordered", ...turn.unordered]) : JSON.stringify(["tools", ...turn]);
}

function sameScript(a: RecordedScript | null, b: RecordedScript | null): boolean {
  if (a === null || b === null) return a === b;
  const same = (x: readonly RecordedTurn[], y: readonly RecordedTurn[]): boolean =>
    Array.isArray(x) && Array.isArray(y) && x.length === y.length && x.every((turn, i) => turnKey(turn) === turnKey(y[i]!));
  return a.operation === b.operation && same(a.control, b.control) && same(a.treatment, b.treatment);
}

/**
 * @internal run; with facts, also appends the facts of each row's calls, and
 * with controls, runs only the control arms, as an exploration's baseline
 * does (#54).
 */
export async function runArms(
  given: Experiment,
  scenario: Scenario,
  options: RunOptions,
  facts: ReadonlyMap<number, Facts>[] | null,
  controls = false,
): Promise<Run> {
  // A script only judges a model that replays it, so the host binds the two.
  if (!sameScript(given.script, options.recorded ?? null)) {
    throw new ValidationError("The host must bind the definition's recorded script to an offline model");
  }
  const ops = toMap(options.operations, "operations");
  const overrides = toMap(options.interventions, "interventions");
  const judges = toMap(options.evaluators, "evaluators");
  const custom = new Set(overrides.keys());
  given.validate(options.target, ops, {
    custom,
    evaluators: new Set(judges.keys()),
    phases: new Map([...overrides].map(([kind, handler]) => [kind, phaseOf(handler)])),
  });
  // Run the form a parsed definition has, whatever the caller built: a legacy definition records v1, and independent
  // sampling with a tolerance states its default confidence.
  const plan = Experiment.parse(given.definition(), { custom });
  const variant = label(options.variant ?? "custom");
  const provenance = { ...environment(), ...checkManifest(options.manifest ?? {}) };
  const stop = options.stop ?? ((): boolean => false);
  const caller = options.signal;
  caller?.throwIfAborted();
  const rows: Trial[] = [];
  const design = plan.withHypothesis("redacted");
  const stated = plan.apiVersion === V3 ? registrations(ops, overrides) : null;
  const finished = (): Run =>
    new Run(plan.name, options.target, variant, [...rows], design, provenance, plan.apiVersion, stated);

  for (let number = 1; number <= plan.trials; number += 1) {
    for (const treatment of controls ? [false] : [false, true]) {
      caller?.throwIfAborted();
      const session = new Session(plan, ops, number, treatment, stop, overrides);
      let metrics: Map<string, number> = new Map();
      let reported: readonly Fact[] = [];
      let decided: readonly Decision[] = [];
      let outcome: Outcome;
      let issues: string[];
      let error: unknown = undefined;
      try {
        session.guard();
        const deadlineAt = performance.now() + plan.deadlineMs;
        const task: Promise<Settled> = execute(scenario, session).then(
          (value) => ({ ok: true, value }),
          (failure: unknown) => ({ ok: false, error: failure }),
        );
        let timer: ReturnType<typeof setTimeout> | undefined;
        let onAbort: (() => void) | undefined;
        const deadline = new Promise<"deadline">((resolve) => {
          timer = setTimeout(() => resolve("deadline"), Math.max(0, deadlineAt - performance.now()));
        });
        const cancelled = new Promise<"cancelled">((resolve) => {
          if (caller === undefined) return;
          onAbort = (): void => resolve("cancelled");
          if (caller.aborted) onAbort();
          else caller.addEventListener("abort", onAbort, { once: true });
        });
        const first = await Promise.race([task, deadline, cancelled]);
        clearTimeout(timer);
        if (onAbort !== undefined) caller?.removeEventListener("abort", onAbort);
        if (first === "cancelled") {
          // Caller cancellation: stop managed work before propagating.
          await session.expire(task);
          session.close();
          throw (caller as AbortSignal).reason;
        }
        const overrun = performance.now() >= deadlineAt;
        if (
          first === "deadline" ||
          (overrun && !(!first.ok && first.error instanceof ExperimentStopped))
        ) {
          await session.expire(task);
          outcome = "Aborted";
          issues = ["deadline"];
        } else if (!first.ok) {
          throw first.error;
        } else {
          const [observed, events] = first.value;
          try {
            const pairs = entries(observed);
            if (pairs.length > MAX_METRICS) {
              throw new ValidationError(`A scenario returns at most ${MAX_METRICS} metrics`);
            }
            metrics = new Map(pairs.map(([k, v]) => [label(k), integer(v, 0, 1000000)]));
          } catch (error) {
            throw error instanceof ValidationError ? markAuthored(error) : error;
          }
          reported = session.reported();
          // A treatment follows the passing control of its trial.
          const control = treatment ? (rows[rows.length - 1] as Trial).facts : null;
          [outcome, issues] = evaluate(plan, events, metrics, {
            treatment,
            trial: number,
            evaluators: judges,
            facts: reported,
            control,
          });
          decided = decide(plan, reported, control, events);
        }
      } catch (failure) {
        if (caller?.aborted && failure === caller.reason) throw failure;
        metrics = new Map();
        if (failure instanceof ExperimentStopped) {
          outcome = "Aborted";
          issues = ["aborted"];
        } else if (session.escaped(failure)) {
          outcome = "Failed";
          issues = ["unhandled"];
          error = failure;
        } else {
          // Trust boundary: an arbitrary plugin exception can contain customer
          // data, so the record keeps only the outcome; the row keeps the error.
          outcome = "Infrastructure Error";
          issues = ["infrastructure"];
          error = failure;
        }
      }
      const events = session.close();
      const latched = session.latched();
      if (latched !== null && outcome !== "Aborted") {
        // A latched defect wins even if the scenario swallowed it.
        outcome = "Infrastructure Error";
        issues = ["infrastructure"];
        metrics = new Map();
        error = latched.error;
      } else if (latched === null && session.capped() && issues.length === 1 && issues[0] === "aborted") {
        // The cap stopped an agent that had already called too often: the loop
        // is the agent's failure, and the run goes on (#77).
        const broken = exhausted(plan, events);
        if (broken.length > 0) {
          outcome = "Failed";
          issues = [...broken, "exhausted"];
        }
      }
      // A row that ended without a decision keeps no facts, as no metrics.
      const decisive =
        outcome !== "Aborted" &&
        outcome !== "Infrastructure Error" &&
        !(issues.length === 1 && issues[0] === "unhandled") &&
        issues[issues.length - 1] !== "exhausted";
      rows.push(
        new Trial(
          number,
          treatment ? "treatment" : "control",
          outcome,
          issues,
          metrics,
          events,
          error ?? session.blamed,
          decisive ? reported : [],
          decisive ? decided : [],
        ),
      );
      facts?.push(session.facts());
      if (outcome === "Aborted" || outcome === "Infrastructure Error") {
        // An arm or a judgment can end after the caller cancelled: the caller's cancellation still wins (#48).
        caller?.throwIfAborted();
        return finished();
      }
      if (!treatment && outcome !== "Passed") break;
    }
  }
  caller?.throwIfAborted();
  return finished();
}
