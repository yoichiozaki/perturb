/**
 * Systematic fault exploration, as python/perturb/exploration.py explores
 * (ADR 0025).
 *
 * The fail, timeout and response_loss signals at every call the agent makes,
 * defer at every call made inside a gather, each kind an adapter offers at the
 * calls it offers it for, and each other effect the definition names at every
 * call of its operation, breadth first up to a depth. A violating fault set is
 * reported once, as a minimal definition that reproduces it; its supersets
 * never run. Only calls that every trial made are explored, so an agent that
 * varies is searched where it is stable and the calls it makes only sometimes
 * are listed instead.
 */

import {
  environment,
  killed,
  registrations,
  runArms,
  type Evaluator,
  type Facts,
  type Intervention,
  type RunOptions,
  type Scenario,
  type Trial,
  type Verdict,
} from "./engine.js";
import {
  Fault,
  MAX_KINDS,
  PHASES,
  RECORD_LIMIT,
  V3,
  ValidationError,
  checkManifest,
  integer,
  isObject,
  label,
  phaseOfKind,
  pythonJson,
  type Capability,
  type Experiment,
  type JsonObject,
  type Phase,
  type Registered,
} from "./model.js";

export const MAX_DEPTH = 16;
export const MAX_BUDGET = 10000;
export const MAX_WORK = 1_000_000;
export const MAX_PARALLEL = 64;
export const HALT_ERROR = "The exploration's halt or work differs from its replay";
export type SearchHalt = "budget" | "stop" | "work" | "size";
/**
 * The most a reader reads of a record (RECORD_LIMIT). A v3alpha1 search stops
 * before a candidate would take its compact explore.json past it (#62); only
 * tests lower it.
 */
export const SEARCH_LIMIT = { bytes: RECORD_LIMIT };
// Six counts add at most four digits each, six more add eight each, and two
// pending counts stay zero. That leaves 54 bytes for halt and stoppedAt (at
// most 38) without moving the original size cut.
const DIGITS = 14 * 9;
// Signals every boundary can raise; the definition's own effects follow them.
const SIGNALS: readonly string[] = ["fail", "timeout", "response_loss"];
/** A search enumerates fault schedules and judges each by its arms; it does not sample a failure rate (ADR 0027). */
export const SAMPLED =
  "A search enumerates fault schedules; it cannot sample independent trials. " +
  "Explore a copy without sampling, or with scripted sampling";
/** A profile fixes the one fault that delivers its case (ADR 0028); a search would judge schedules its evaluator does not bind. */
export const PROFILED =
  "A profile fixes the one fault that delivers its case; a search cannot " +
  "vary it. Explore the scenario with a definition that names no profile";

/**
 * A candidate's treatment arms by what they showed. failed counts those that
 * failed with every fault fired and every declared change confirmed; missed
 * those in which a fault did not fire or, in perturb.dev/v3alpha1, never
 * applied. A trial whose control did not pass has no treatment.
 */
export class Treatments {
  constructor(
    readonly passed = 0,
    readonly failed = 0,
    readonly missed = 0,
  ) {}

  document(): JsonObject {
    return { passed: this.passed, failed: this.failed, missed: this.missed };
  }
}

/**
 * What one rule of a candidate did in its treatment arms, in
 * perturb.dev/v3alpha1: the treatments in which its injection applied, was
 * ineffective, or stayed unknown.
 */
export class Exposure {
  constructor(
    readonly applied = 0,
    readonly ineffective = 0,
    readonly unknown = 0,
  ) {}

  document(): JsonObject {
    return { applied: this.applied, ineffective: this.ineffective, unknown: this.unknown };
  }
}

/**
 * A candidate's verdict: violation when a treatment counts toward failed,
 * passed when the run passed, ineffective in perturb.dev/v3alpha1 when every
 * control passed and every treatment changed nothing (each is Not Exercised
 * only because a fault that fired was ineffective at its call, never unknown),
 * and incomplete otherwise, including when only a control failed.
 */
export type CandidateVerdict = Verdict | "ineffective";

/**
 * One explored fault set, its verdict and the issues of its arms that did not
 * pass. evidence holds the rows of the first trial that shows the verdict;
 * exposures one Exposure per fault in perturb.dev/v3alpha1 (empty in v1); and
 * exposed the treatments in which every rule applied (0 in v1).
 */
export class Candidate {
  constructor(
    readonly faults: readonly Fault[],
    readonly verdict: CandidateVerdict,
    readonly issues: readonly string[],
    readonly evidence: readonly Trial[] = [],
    readonly treatments: Treatments = new Treatments(),
    readonly exposures: readonly Exposure[] = [],
    readonly exposed = 0,
  ) {}
}

/**
 * A call that only some arms made after their last injection, so it was not
 * explored: the k-th invocation of operation by agent, made in trials of the
 * trials. after is the candidate whose treatments showed it, or 0 for the control.
 */
export class VariedCall {
  constructor(
    readonly after: number,
    readonly operation: string,
    readonly agent: string,
    readonly invocation: number,
    readonly trials: number,
  ) {}

  document(): JsonObject {
    return {
      after: this.after,
      operation: this.operation,
      agent: this.agent,
      invocation: this.invocation,
      trials: this.trials,
    };
  }
}

/**
 * A call the search placed faults on: the k-th invocation of operation by
 * agent, which every arm made after its last injection. ordinal is its number
 * among the arm's calls when every arm made it at the same one, else 0; a
 * failure that lasts or an outage starts there, so it goes only on a call with
 * an ordinal (#76). committed, concurrent and offers hold in every one of
 * those arms; they decide which effects can act there. phase is set on the
 * call that candidate's last fault hit when that effect continued the call in
 * every arm: the search puts only effects of a later phase there (ADR 0066).
 */
export class SearchedCall {
  constructor(
    readonly after: number,
    readonly operation: string,
    readonly agent: string,
    readonly invocation: number,
    readonly ordinal: number,
    readonly capability: Capability,
    readonly committed: boolean,
    readonly concurrent: boolean,
    readonly offers: readonly string[],
    readonly phase: Phase | null = null,
  ) {}

  document(): JsonObject {
    const doc: JsonObject = {
      after: this.after,
      operation: this.operation,
      agent: this.agent,
      invocation: this.invocation,
      ordinal: this.ordinal,
      capability: this.capability,
      committed: this.committed,
      concurrent: this.concurrent,
      offers: [...this.offers],
    };
    if (this.phase !== null) doc["phase"] = this.phase;
    return doc;
  }
}

/** The rows of trials 2 to trials of candidate after, which passed and was extended. */
export class Extension {
  constructor(
    readonly after: number,
    readonly rows: readonly Trial[],
  ) {}
}

/**
 * The space a perturb.dev/v3alpha1 search covered and what it left out:
 * eligible fault sets could act at their calls; attempted ran (passed,
 * violation, incomplete and ineffective by verdict); superset
 * contained a finding; budget, stopped or size were still pending when the
 * budget, a stop or the size of the record ended the search: the next
 * candidate would have taken explore.json past what a reader reads.
 * incompatible counts placements where the effect
 * cannot act, varied the calls only some arms made and combined the fault sets
 * that would add a fault on an operation of alone to others; none is
 * eligible. A fault on an operation of alone is tried only by itself, and a
 * candidate that holds one is never extended (#72). baseline, extended and
 * calls are what a reader needs to replay the search, with the exploration's
 * registrations. The offers of calls are declarations of the host; the rest
 * of each call is shown by the arms that made it.
 */
export class Boundary {
  constructor(
    readonly baseline: readonly Trial[],
    readonly extended: readonly Extension[],
    readonly calls: readonly SearchedCall[],
    readonly eligible: number,
    readonly attempted: number,
    readonly passed: number,
    readonly violation: number,
    readonly incomplete: number,
    readonly ineffective: number,
    readonly exposed: number,
    readonly incompatible: number,
    readonly superset: number,
    readonly varied: number,
    readonly budget: number,
    readonly stopped: number,
    readonly size = 0,
    readonly alone: readonly string[] = [],
    readonly combined = 0,
  ) {}
}

/**
 * The fault sets explore ran, in order, and what they found. control is the
 * verdict of the definition's control arms, which must pass before any fault
 * runs; complete is false when the budget, a stop or the size of the record
 * ended the search; varied
 * lists the calls only some trials made; boundary is the searched space in
 * perturb.dev/v3alpha1 and null in v1. baseline holds the rows of the
 * definition's control arms, the only arms of the definition that a search
 * runs, with their errors, in memory only; a v3alpha1 record keeps them in
 * boundary, and a search read from a file has none. A perturb.dev/v3alpha1
 * search also states what the host registered (ADR 0052) and its manifest,
 * the provenance a run records.
 */
export class Exploration {
  constructor(
    readonly design: Experiment,
    readonly variant: string,
    readonly depth: number,
    readonly budget: number,
    readonly control: Verdict,
    readonly candidates: readonly Candidate[],
    readonly complete: boolean,
    readonly varied: readonly VariedCall[] = [],
    readonly boundary: Boundary | null = null,
    readonly baseline: readonly Trial[] = [],
    readonly registered: Registered | null = null,
    readonly manifest: Readonly<Record<string, string>> = {},
    readonly work: number | null = null,
    readonly halt: SearchHalt | null = null,
    /** The cursor of a stop that interrupted the proposal count. */
    readonly stoppedAt: number | null = null,
    /** Proposals examined, including pruned ones and the drain. Derived on replay. */
    readonly examined: number = 0,
  ) {}

  /**
   * violation for a finding or a failing control, incomplete for an empty or
   * incomplete search, an incomplete candidate or a search in which no
   * candidate passed (every one changed nothing), else passed: the exit codes
   * 1, 3 and 0.
   */
  get verdict(): Verdict {
    if (this.control !== "passed") return this.control;
    const verdicts = new Set(this.candidates.map((c) => c.verdict));
    if (verdicts.has("violation")) return "violation";
    if (!verdicts.has("passed") || verdicts.has("incomplete") || !this.complete) return "incomplete";
    return "passed";
  }

  /** One definition per violating candidate: the design with its faults, named <name>-finding-N. */
  get findings(): Experiment[] {
    const stem = this.design.name.slice(0, 50);
    return this.candidates
      .filter((c) => c.verdict === "violation")
      .map((c, n) => this.design.derive({ name: `${stem}-finding-${n + 1}`, faults: c.faults }));
  }

  /** The explore.json object. */
  document(): JsonObject {
    const v3 = this.design.apiVersion === V3;
    const facts = this.design.facts.length > 0;
    const doc: JsonObject = {
      apiVersion: this.design.apiVersion,
      name: this.design.name,
      target: this.design.target,
      variant: this.variant,
      depth: this.depth,
      budget: this.budget,
      ...(v3 && this.work !== null ? { work: this.work } : {}),
      control: this.control,
      complete: this.complete,
      ...(v3 && this.halt !== null ? { halt: this.halt } : {}),
      ...(v3 && this.stoppedAt !== null ? { stoppedAt: this.stoppedAt } : {}),
      verdict: this.verdict,
      candidates: this.candidates.map((c) => candidateDocument(c, v3, facts)),
      findings: this.candidates.flatMap((c, n) => (c.verdict === "violation" ? [n + 1] : [])),
      varied: this.varied.map((v) => v.document()),
    };
    if (this.boundary !== null) doc["boundary"] = boundaryDocument(this.boundary, facts);
    doc["design"] = orderedDefinition(this.design.withHypothesis("redacted").definition());
    if (v3) {
      if (this.registered === null) throw new ValidationError(`A ${V3} exploration states what the host registered`);
      doc["registered"] = this.registered.document();
      doc["manifest"] = { ...this.manifest };
    }
    return doc;
  }
}

function candidateDocument(c: Candidate, v3: boolean, facts: boolean): JsonObject {
  return {
    faults: c.faults.map(exact),
    verdict: c.verdict,
    treatments: c.treatments.document(),
    ...(v3 ? { exposures: c.exposures.map((x) => x.document()), exposed: c.exposed } : {}),
    issues: [...c.issues],
    evidence: c.evidence.map((row) => rowDocument(row, v3, facts)),
  };
}

function extensionDocument(x: Extension, facts: boolean): JsonObject {
  return { after: x.after, rows: x.rows.map((row) => rowDocument(row, true, facts)) };
}

/** The bytes part takes in a compact explore.json, with the comma before it; every SDK writes only ASCII. */
function sizeOf(part: unknown): number {
  return pythonJson(part, "compact").length + 1;
}

function boundaryDocument(b: Boundary, facts: boolean): JsonObject {
  return {
    baseline: b.baseline.map((row) => rowDocument(row, true, facts)),
    extended: b.extended.map((x) => extensionDocument(x, facts)),
    calls: b.calls.map((c) => c.document()),
    alone: [...b.alone],
    eligible: b.eligible,
    attempted: b.attempted,
    passed: b.passed,
    violation: b.violation,
    incomplete: b.incomplete,
    ineffective: b.ineffective,
    exposed: b.exposed,
    omitted: {
      incompatible: b.incompatible,
      superset: b.superset,
      varied: b.varied,
      alone: b.combined,
      budget: b.budget,
      stopped: b.stopped,
      size: b.size,
    },
  };
}

/** A definition's fields in the order the SDKs write them. */
export function orderedDefinition(definition: JsonObject): JsonObject {
  const doc: JsonObject = {};
  for (const key of ["apiVersion", "name", "target", "hypothesis", "trials", "seed", "max_calls", "deadline_ms"]) {
    if (key in definition) doc[key] = definition[key];
  }
  doc["faults"] = definition["faults"];
  doc["checks"] = definition["checks"];
  for (const key of ["facts", "sampling", "tolerance", "confidence", "domains", "script"]) {
    if (key in definition) doc[key] = definition[key];
  }
  return doc;
}

/**
 * A candidate's fault as explore.json writes it: an outage of a domain from a
 * call, a failure that lasts from a call, or an effect at one call.
 */
export function exact(fault: Fault): JsonObject {
  if (fault.kind === "outage") {
    const outage: JsonObject = { kind: fault.kind, domain: fault.domain, start: fault.start, limit: fault.limit };
    if (fault.ms !== null) outage["ms"] = fault.ms;
    if (fault.until !== null) outage["until"] = fault.until;
    return outage;
  }
  if (fault.invocation === null) {
    return { operation: fault.operation, kind: fault.kind, agent: fault.agent, start: fault.start, limit: fault.limit };
  }
  const doc: JsonObject = {
    operation: fault.operation,
    kind: fault.kind,
    agent: fault.agent,
    invocation: fault.invocation,
  };
  if (fault.ms !== null) doc["ms"] = fault.ms;
  if (fault.value !== null) doc["value"] = fault.value;
  if (fault.calls !== null) doc["calls"] = fault.calls;
  return doc;
}

function ordinal(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

/** A run.json row, with metrics in ordinal order as the SDKs write them. */
function rowDocument(row: Trial, attempts: boolean, facts: boolean): JsonObject {
  const doc: JsonObject = {
    trial: row.trial,
    arm: row.arm,
    outcome: row.outcome,
    issues: [...row.issues],
    metrics: Object.fromEntries([...row.metrics].sort(([a], [b]) => ordinal(a, b))),
    events: row.events.map((e) => e.document(attempts)),
  };
  if (facts) {
    doc["facts"] = row.facts.map((f) => f.document());
    doc["decisions"] = row.decisions.map((d) => d.document());
  }
  return doc;
}

// A rule that did not fire, or in v3alpha1 never applied, cannot be credited
// with a failure. An unhandled signal, or the call cap after a broken calls
// check (#77), ends the arm before evaluation can add miss-N or unexposed-N
// issues.
export function missed(row: Trial, size: number): boolean {
  if ((row.issues.length === 1 && row.issues[0] === "unhandled") || row.issues.at(-1) === "exhausted") {
    const applied = new Set(
      row.events
        .filter((e) => e.kind === "inject" && (e.exposure === null || e.exposure === "applied"))
        .map((e) => e.rule),
    );
    return applied.size < size;
  }
  return row.issues.some((i) => i.startsWith("miss-") || i.startsWith("unexposed-"));
}

/** Require injection and any declared change evidence before attribution. */
export function failed(row: Trial, size: number, blockers: ReadonlySet<string>): boolean {
  return (
    row.arm === "treatment" &&
    row.outcome === "Failed" &&
    !missed(row, size) &&
    !row.issues.some((i) => blockers.has(i))
  );
}

export function treatmentsOf(rows: readonly Trial[], size: number, blockers: ReadonlySet<string>): Treatments {
  const treated = rows.filter((row) => row.arm === "treatment");
  return new Treatments(
    treated.filter((row) => row.outcome === "Passed").length,
    treated.filter((row) => failed(row, size, blockers)).length,
    treated.filter((row) => missed(row, size)).length,
  );
}

/** Each rule's treatments by what its injections did there (#76). */
export function exposures(rows: readonly Trial[], size: number): Exposure[] {
  const counts = Array.from({ length: size }, () => ({ applied: 0, ineffective: 0, unknown: 0 }));
  for (const row of rows) {
    if (row.arm !== "treatment") continue;
    for (const [rule, exposure] of shownExposures(row)) {
      const count = counts[rule - 1] as Record<string, number>;
      count[exposure] = (count[exposure] ?? 0) + 1;
    }
  }
  return counts.map((c) => new Exposure(c.applied, c.ineffective, c.unknown));
}

/**
 * What each rule injected in a treatment did there: applied if one of its
 * injections applied, else unknown if one stayed unknown, else ineffective.
 * Rules without a stated exposure are left out.
 */
export function shownExposures(row: Trial): Map<number, string> {
  const shown = new Map<number, Set<string>>();
  for (const e of row.events) {
    if (e.kind === "inject" && e.exposure !== null) {
      const kinds = shown.get(e.rule) ?? new Set<string>();
      kinds.add(e.exposure);
      shown.set(e.rule, kinds);
    }
  }
  return new Map(
    [...shown].map(([rule, kinds]) => [
      rule,
      ["applied", "unknown", "ineffective"].find((k) => kinds.has(k)) as string,
    ]),
  );
}

/** The treatments in which every rule applied. */
export function exposedCount(rows: readonly Trial[], size: number): number {
  return rows.filter((row) => {
    if (row.arm !== "treatment") return false;
    const applied = new Set(
      row.events.filter((e) => e.kind === "inject" && e.exposure === "applied").map((e) => e.rule),
    );
    for (let rule = 1; rule <= size; rule += 1) if (!applied.has(rule)) return false;
    return true;
  }).length;
}

/**
 * A treatment that changed nothing: Not Exercised only because rules that
 * fired never applied (unexposed-N), and every injection of those rules was
 * ineffective, never unknown (#50).
 */
export function idle(row: Trial): boolean {
  if (row.arm !== "treatment" || row.outcome !== "Not Exercised" || row.issues.length === 0) return false;
  if (!row.issues.every((i) => i.startsWith("unexposed-"))) return false;
  const rules = new Set(row.issues.map((i) => Number(i.slice("unexposed-".length))));
  return row.events.every((e) => e.kind !== "inject" || !rules.has(e.rule) || e.exposure === "ineffective");
}

/** Every control passed and every treatment changed nothing (#50). */
function ineffective(rows: readonly Trial[], trials: number): boolean {
  const controls = rows.filter((row) => row.arm === "control");
  const treated = rows.filter((row) => row.arm === "treatment");
  return (
    controls.length === trials &&
    treated.length === trials &&
    controls.every((row) => row.outcome === "Passed") &&
    treated.every(idle)
  );
}

function evidenceOf(
  verdict: CandidateVerdict,
  rows: readonly Trial[],
  size: number,
  blockers: ReadonlySet<string>,
): Trial[] {
  const shows = (row: Trial): boolean =>
    verdict === "violation" ? failed(row, size, blockers) : verdict === "passed" || row.outcome !== "Passed";
  const trial = rows.find(shows)?.trial;
  return rows.filter((r) => r.trial === trial);
}

export class Site {
  constructor(
    readonly operation: string,
    readonly agent: string,
    readonly invocation: number,
    readonly capability: Capability,
    readonly committed: boolean,
    readonly concurrent = false,
    readonly offers: ReadonlySet<string> = new Set(),
    /** The call's number in every arm, or 0 when the arms made it at different ones (#76). */
    readonly ordinal = 0,
    /**
     * The phase of the continuing effect the candidate's last fault put on
     * this call, which it already holds; only a later phase goes here.
     */
    readonly phase: Phase | null = null,
  ) {}
}

/** An arm's row and the facts the engine kept about its calls. */
export type ArmFacts = readonly [Trial, ReadonlyMap<number, Facts>];

/** The listing of a site the search placed faults on. */
export function searched(after: number, s: Site): SearchedCall {
  return new SearchedCall(
    after,
    s.operation,
    s.agent,
    s.invocation,
    s.ordinal,
    s.capability,
    s.committed,
    s.concurrent,
    [...s.offers].sort(ordinal),
    s.phase,
  );
}

/**
 * The calls each arm made after its own last injection, first appearance
 * first: those every arm made, and those only some made, with how many. A call
 * is the k-th invocation of its operation by its agent, counted from the
 * start. A write is committed, a call concurrent and a kind offered there when
 * that holds in every arm; its ordinal is its number among the arm's calls
 * when that is the same in every arm.
 *
 * With phases, a perturb.dev/v3alpha1 search's, the same call comes first
 * when every arm's last injection, the candidate's last fault at its exact
 * call, continued that call: its phase is set, and only a later phase goes
 * there (ADR 0066). A delay counts only in a timed arm, where it moves the
 * clock.
 */
export function sites(
  arms: readonly ArmFacts[],
  operations: ReadonlyMap<string, Capability>,
  phases: ReadonlyMap<string, Phase> | null = null,
  timed = false,
): [Site[], [Site, number][]] {
  interface Made {
    readonly operation: string;
    readonly agent: string;
    readonly invocation: number;
    made: number;
    commits: number;
    concurrent: number;
    offers: ReadonlySet<string>;
    ordinals: Set<number>;
  }
  const made = new Map<string, Made>();
  // The call each arm's last injection continued, with its phase, and what
  // each arm showed there. The fault is exact, so every arm that continued
  // names one call.
  const same: ([string, string, number, Phase] | null)[] = [];
  const kept: [number, Facts | undefined][] = [];
  for (const [row, facts] of arms) {
    const injections = row.events.filter((e) => e.kind === "inject");
    const final = injections.at(-1);
    const last = final?.seq ?? 0;
    const hit =
      phases !== null && final !== undefined && final.stop !== true && (timed || final.name !== "delay")
        ? final
        : null;
    let held: [string, string, number] | null = null;
    const counts = new Map<string, number>();
    let number = 0;
    for (const e of row.events) {
      if (e.kind !== "call") continue;
      number += 1;
      const called = `${e.name}\u0000${e.agent}`;
      const n = (counts.get(called) ?? 0) + 1;
      counts.set(called, n);
      if (hit !== null && e.seq === hit.call) {
        held = [e.name, e.agent, n];
        kept.push([number, facts.get(e.seq)]);
      }
      if (e.seq <= last) continue;
      const key = `${called}\u0000${n}`;
      const fact = facts.get(e.seq);
      const offers = fact?.offers ?? new Set<string>();
      const entry = made.get(key);
      if (entry === undefined) {
        made.set(key, {
          operation: e.name,
          agent: e.agent,
          invocation: n,
          made: 1,
          commits: Number(fact?.committed ?? false),
          concurrent: Number(fact?.concurrent ?? false),
          offers: new Set(offers),
          ordinals: new Set([number]),
        });
      } else {
        entry.made += 1;
        entry.commits += Number(fact?.committed ?? false);
        entry.concurrent += Number(fact?.concurrent ?? false);
        entry.offers = new Set([...entry.offers].filter((k) => offers.has(k)));
        entry.ordinals.add(number);
      }
    }
    same.push(hit === null || held === null ? null : [...held, phaseOfKind(hit.name, phases ?? new Map())]);
  }
  const every: Site[] = [];
  const some: [Site, number][] = [];
  const only = same[0];
  if (only !== undefined && only !== null && !same.includes(null)) {
    const [op, agent, n, phase] = only;
    const places = new Set(kept.map(([place]) => place));
    const shown = kept.map(([, f]) => f);
    // response_loss, the one effect of the last phase, ends its call.
    every.push(
      new Site(
        op,
        agent,
        n,
        operations.get(op) as Capability,
        shown.every((f) => f?.committed ?? false),
        shown.every((f) => f?.concurrent ?? false),
        new Set(
          [...(shown[0]?.offers ?? [])].filter((k) => shown.every((f) => f?.offers.has(k) ?? false)),
        ),
        places.size === 1 ? (places.values().next().value as number) : 0,
        phase,
      ),
    );
  }
  for (const entry of made.values()) {
    const site = new Site(
      entry.operation,
      entry.agent,
      entry.invocation,
      operations.get(entry.operation) as Capability,
      entry.commits === arms.length,
      entry.concurrent === arms.length,
      entry.offers,
      entry.ordinals.size === 1 ? (entry.ordinals.values().next().value as number) : 0,
    );
    if (entry.made === arms.length) every.push(site);
    else some.push([site, entry.made]);
  }
  return [every, some];
}

/**
 * A fault without its place. A definition's effect keeps its operation and
 * agent. A failure that lasts fails up to limit calls of the site's operation
 * and agent from the site's call on; an outage takes domain down from there
 * with the limit, ms and until of the definition's rule (#76).
 */
export class Effect {
  constructor(
    readonly kind: string,
    readonly ms: number | null = null,
    readonly value: string | null = null,
    readonly operation: string | null = null,
    readonly agent: string | null = null,
    readonly offered = false,
    readonly lasts = false,
    readonly domain: string | null = null,
    readonly members: ReadonlySet<string> = new Set(),
    readonly limit = 256,
    readonly until: string | null = null,
    readonly calls: number | null = null,
    /** Where it acts on a call (ADR 0023). */
    readonly phase: Phase = "admit",
  ) {}

  /**
   * Whether it belongs there: its operation and agent, if it names them, or
   * a member of the domain it takes down.
   */
  matches(site: Site): boolean {
    if (this.domain !== null) return this.members.has(site.operation);
    return (
      (this.operation === null || this.operation === site.operation) &&
      (this.agent === null || this.agent === site.agent)
    );
  }

  /** Whether it can act there, so no candidate misses. Only for a site it matches. */
  fits(site: Site): boolean {
    if (this.lasts || this.domain !== null) return site.ordinal > 0;
    if (this.offered) return site.offers.has(this.kind);
    if (this.kind === "defer") return site.concurrent;
    if (this.kind === "replace") return site.capability === "read";
    if (this.kind === "response_loss" || this.kind === "late" || this.kind === "redeliver") {
      return site.capability === "write" && site.committed;
    }
    return true;
  }

  /** Whether it puts a fault on an operation tried alone. */
  lone(site: Site, alone: ReadonlySet<string>): boolean {
    if (this.domain !== null) return [...this.members].some((m) => alone.has(m));
    return alone.has(site.operation);
  }

  /** The rule it is at that site. */
  fault(site: Site): Fault {
    if (this.domain !== null) {
      return new Fault(
        "",
        "outage",
        null,
        null,
        null,
        10000,
        site.ordinal,
        256,
        this.limit,
        this.ms,
        null,
        this.domain,
        this.until,
      );
    }
    if (this.lasts) {
      return new Fault(site.operation, this.kind, site.agent, null, null, 10000, site.ordinal, 256, this.limit);
    }
    return new Fault(
      site.operation,
      this.kind,
      site.agent,
      null,
      site.invocation,
      undefined,
      undefined,
      undefined,
      undefined,
      this.ms,
      this.value,
      null,
      null,
      this.calls,
    );
  }
}

/**
 * Whether a candidate's fault is on an operation tried alone: its own, or for
 * an outage a member of its domain.
 */
export function triedAlone(fault: Fault, plan: Experiment, alone: ReadonlySet<string>): boolean {
  if (fault.kind === "outage") {
    return plan.domains.some((d) => d.name === fault.domain && d.operations.some((o) => alone.has(o)));
  }
  return alone.has(fault.operation);
}

/**
 * Issues that keep a failure from being attributed to the faults: a declared
 * change that left no evidence, and then an unhandled signal or the call cap's
 * stop, which bypass all probes.
 */
export function blockers(plan: Experiment): ReadonlySet<string> {
  const found = new Set(plan.checks.flatMap((c, n) => (c.kind === "changed" ? [`missing-${n + 1}`] : [])));
  if (found.size > 0) {
    found.add("unhandled");
    found.add("exhausted");
  }
  return found;
}

/**
 * The effects a search places, in the order it places them at each site: the
 * signals, defer, each registered custom kind, each other effect the
 * definition names and then, in perturb.dev/v3alpha1, each failure that lasts
 * and each outage the definition names, in its order (#76). A fail or timeout
 * rule with a limit above 1 lasts: it is placed from each call of its
 * operation (and agent, if it names one) on, with its limit. An outage rule is
 * placed from each call into its domain on, with its limit, ms and until. A
 * search places neither unless the definition names it: a fault that does not
 * end would fail every goal the checks set, whatever the agent does. A late
 * rule the definition names is placed, like response_loss, at each call of its
 * write that committed in every arm (ADR 0064), and so is a redeliver rule
 * (ADR 0066). Each effect states its phase, from the custom kinds' phases.
 */
export function effects(
  plan: Experiment,
  kinds: readonly string[],
  phases: ReadonlyMap<string, Phase> | null = null,
): Effect[] {
  const declared = phases ?? new Map<string, Phase>();
  const phase = (kind: string): Phase => phaseOfKind(kind, declared);
  const placed = [...SIGNALS, "defer"].map(
    (k) => new Effect(k, null, null, null, null, false, false, null, new Set(), 256, null, null, phase(k)),
  );
  placed.push(
    ...kinds.map((k) => new Effect(k, null, null, null, null, true, false, null, new Set(), 256, null, null, phase(k))),
  );
  for (const f of plan.faults) {
    // An outage takes down a domain, not a call; it is placed below.
    if (f.kind === "outage") continue;
    if (!([...SIGNALS, "defer"].includes(f.kind) && f.ms === null && f.value === null)) {
      placed.push(
        new Effect(
          f.kind,
          f.ms,
          f.value,
          f.operation,
          f.agent,
          false,
          false,
          null,
          new Set(),
          256,
          null,
          f.calls,
          phase(f.kind),
        ),
      );
    }
  }
  if (plan.apiVersion !== V3) return placed;
  for (const f of plan.faults) {
    if (f.kind === "outage") {
      const members = plan.domains.find((d) => d.name === f.domain)?.operations ?? [];
      placed.push(
        new Effect("outage", f.ms, null, null, null, false, false, f.domain, new Set(members), f.limit, f.until),
      );
    } else if ((f.kind === "fail" || f.kind === "timeout") && f.limit > 1 && f.invocation === null) {
      placed.push(new Effect(f.kind, null, null, f.operation, f.agent, false, true, null, new Set(), f.limit));
    }
  }
  return placed;
}

/** Every field of a fault, so that two faults are the same only when every field is. */
function faultKey(f: Fault): string {
  return JSON.stringify([
    f.operation,
    f.kind,
    f.agent,
    f.after,
    f.invocation,
    f.chance,
    f.start,
    f.end,
    f.limit,
    f.ms,
    f.value,
    f.domain,
    f.until,
    f.calls,
  ]);
}

/** A fault set as a value: its distinct faults in a fixed order. */
function setKey(faults: readonly Fault[]): string {
  return JSON.stringify([...new Set(faults.map(faultKey))].sort());
}

/** Whether two fault lists are the same, in order. */
export function sameFaults(a: readonly Fault[], b: readonly Fault[]): boolean {
  return a.length === b.length && a.every((f, n) => faultKey(f) === faultKey(b[n] as Fault));
}

/**
 * The order a search proposes fault sets in and what it counts. Frontiers are
 * (prefix, sites) pairs, first in first out; each proposes its prefix plus one
 * effect at one site, site by site. A proposal already run is skipped, as is a
 * superset of a finding; a failure that lasts from a call contains the fail at
 * that call (#76). A fault on an operation of alone goes only on the empty
 * prefix; added to another it is counted, not proposed. Both explore and
 * the reader of its document drive this, so they cannot disagree about the
 * boundary.
 */
export class Search {
  private readonly frontiers: [readonly Fault[], readonly Site[]][] = [];
  private current: Generator<[readonly Fault[], Site, Effect, ReadonlySet<string>], void, undefined> | null = null;
  examined = 0;
  cut: "work" | "stop" | null = null;
  private readonly seen = new Set<string>();
  private readonly queued = new Map<string, readonly Fault[]>();
  private readonly found: string[][] = [];
  private readonly fitting = new Set<string>();
  private readonly unfit = new Set<string>();
  private readonly supersets = new Set<string>();
  private readonly combinations = new Set<string>();
  // Each proposal's faults with the single fail that each failure that lasts
  // contains, as first proposed.
  private readonly covers = new Map<string, ReadonlySet<string>>();

  constructor(
    private readonly effects: readonly Effect[],
    private readonly alone: ReadonlySet<string> = new Set(),
    private readonly work: number | null = null,
  ) {
  }

  // A latched stop finishes at most this accounting page. Speculation must
  // not enter another page while this one has uncommitted proposals.
  get pageEnd(): boolean {
    return this.examined > 0 && this.examined % 128 === 0;
  }

  add(prefix: readonly Fault[], sites: readonly Site[]): void {
    this.frontiers.push([prefix, sites]);
  }

  private *propose(
    prefix: readonly Fault[], sites: readonly Site[],
  ): Generator<[readonly Fault[], Site, Effect, ReadonlySet<string>], void, undefined> {
    const covered = this.covers.get(setKey(prefix)) ?? new Set(prefix.map(faultKey));
    for (const site of sites) {
      for (const e of this.effects) {
        if (
          !e.matches(site) ||
          (site.phase !== null && PHASES.indexOf(e.phase) <= PHASES.indexOf(site.phase))
        ) {
          continue;
        }
        yield [prefix, site, e, covered];
      }
    }
  }

  /** The next fault set to run, or null when no frontier has one. */
  next(speculative = false, poll?: () => boolean): Fault[] | null {
    while (true) {
      if (this.cut !== null || (speculative && this.pageEnd)) return null;
      if (this.current === null) {
        const frontier = this.frontiers.shift();
        if (frontier === undefined) return null;
        this.current = this.propose(frontier[0], frontier[1]);
      }
      const step = this.current.next();
      if (step.done) {
        this.current = null;
        continue;
      }
      // Peek only for existence at an exact limit.
      if (this.examined === this.work) {
        this.cut = "work";
        return null;
      }
      if (poll?.()) {
        this.cut = "stop";
        return null;
      }
      this.examined += 1;
      const [prefix, site, e, basis] = step.value;
      const fault = e.fault(site);
      const proposal = [...prefix, fault];
      const key = setKey(proposal);
      if (!e.fits(site)) {
        this.unfit.add(key);
        continue;
      }
      if (prefix.length > 0 && e.lone(site, this.alone)) {
        this.combinations.add(key);
        continue;
      }
      this.fitting.add(key);
      if (this.seen.has(key) || this.queued.has(key)) continue;
      const covered = new Set([...basis, faultKey(fault)]);
      if (e.lasts) covered.add(faultKey(new Fault(site.operation, e.kind, site.agent, null, site.invocation)));
      if (!this.covers.has(key)) this.covers.set(key, covered);
      if (this.found.some((f) => f.every((k) => covered.has(k)))) {
        this.supersets.add(key);
        continue;
      }
      this.queued.set(key, proposal);
      return proposal;
    }
  }

  /** Commit one completed proposal, discarding it if an earlier result found its subset. */
  commit(faults: readonly Fault[], verdict: CandidateVerdict): boolean {
    const key = setKey(faults);
    this.queued.delete(key);
    const covered = this.covers.get(key) ?? new Set(faults.map(faultKey));
    if (this.found.some((f) => f.every((k) => covered.has(k)))) {
      this.supersets.add(key);
      return false;
    }
    this.seen.add(key);
    if (verdict === "violation") this.found.push([...new Set(faults.map(faultKey))]);
    return true;
  }

  /** The reader's sequential replay uses the same ordered commit. */
  ran(faults: readonly Fault[], verdict: CandidateVerdict): void {
    this.commit(faults, verdict);
  }

  discardIfSuperset(faults: readonly Fault[]): boolean {
    const key = setKey(faults);
    const covered = this.covers.get(key) ?? new Set(faults.map(faultKey));
    if (!this.found.some((f) => f.every((k) => covered.has(k)))) return false;
    this.queued.delete(key);
    this.supersets.add(key);
    return true;
  }

  /** Count pending proposals against committed findings only. */
  drain(stop?: () => boolean, stoppedAt: number | null = null): number {
    // Lookahead predates some committed findings. Recheck those proposals
    // without using their results, then enumerate the remaining frontiers.
    for (const faults of this.queued.values()) this.discardIfSuperset(faults);
    const latched = stop?.() === true;
    const interrupted = (): boolean =>
      stoppedAt !== null ? this.examined === stoppedAt : latched ? this.pageEnd : stop?.() === true;
    while (this.next(false, interrupted) !== null) {
      // next queues each distinct eligible set.
    }
    return this.queued.size;
  }

  halt(control: Verdict, baseline: readonly Trial[], pending: number, over: boolean, sized: boolean): SearchHalt | null {
    if (control === "incomplete" && baseline.some((r) => r.issues.length === 1 && r.issues[0] === "aborted")) return "stop";
    return this.cut ?? (pending === 0 ? null : over ? "budget" : sized ? "size" : "stop");
  }

  get superset(): number {
    return this.supersets.size;
  }

  get incompatible(): number {
    return [...this.unfit].filter((key) => !this.fitting.has(key)).length;
  }

  get combined(): number {
    return this.combinations.size;
  }
}

/** @internal An integer option of a search from 1 to maximum. */
export function bounded(name: string, value: unknown, maximum: number): number {
  try {
    return integer(value, 1, maximum);
  } catch (error) {
    if (error instanceof ValidationError) throw new ValidationError(`${name} must be from 1 to ${maximum}`);
    throw error;
  }
}

export function boundaryOf(
  baseline: readonly Trial[],
  extended: readonly Extension[],
  calls: readonly SearchedCall[],
  candidates: readonly Candidate[],
  search: Search,
  varied: number,
  budget: number,
  stopped: number,
  size = 0,
  alone: readonly string[] = [],
): Boundary {
  const count = (verdict: CandidateVerdict): number => candidates.filter((c) => c.verdict === verdict).length;
  return new Boundary(
    baseline,
    extended,
    calls,
    candidates.length + search.superset + budget + stopped + size,
    candidates.length,
    count("passed"),
    count("violation"),
    count("incomplete"),
    count("ineffective"),
    candidates.filter((c) => c.exposed > 0).length,
    search.incompatible,
    search.superset,
    varied,
    budget,
    stopped,
    size,
    alone,
    search.combined,
  );
}

export interface ExploreOptions {
  readonly target: string;
  readonly operations: ReadonlyMap<string, Capability> | Readonly<Record<string, Capability>>;
  readonly variant?: string;
  /** At most this many faults per candidate, 1 to 16 (default 2). */
  readonly depth?: number;
  /** Run at most this many candidates, 1 to 10000 (default 256). */
  readonly budget?: number;
  /** Examine at most this many proposals in v3, including the drain (1 to 1000000, otherwise unlimited). */
  readonly work?: number;
  /** Run this many proposals concurrently, 1 to 64 (default 1). */
  readonly parallel?: number;
  /** Path to a reader-verified v3 exploration to continue without re-running its candidates. */
  readonly resume?: string;
  /**
   * Polled before each step and each candidate's turn. Once true, no candidate
   * starts and the search is incomplete; what ran ahead of its turn is not
   * recorded, even if it had completed.
   */
  readonly stop?: () => boolean;
  readonly evaluators?: ReadonlyMap<string, Evaluator> | Readonly<Record<string, Evaluator>>;
  readonly interventions?: ReadonlyMap<string, Intervention> | Readonly<Record<string, Intervention>>;
  /** Provenance labels a perturb.dev/v3alpha1 search records, with the rules of a run's manifest. */
  readonly manifest?: Readonly<Record<string, string>>;
  /**
   * Registered operations, such as a model an adapter observes, whose faults
   * are tried only by themselves: no candidate adds one to another fault and
   * none that holds one is extended (perturb.dev/v3alpha1 searches).
   */
  readonly alone?: readonly string[];
  /** Called with the number of candidates recorded after each one, as a command line reports how far a search got. */
  readonly progress?: (recorded: number) => void;
  /** Cancels the search: the current arm stops and explore rejects with the signal's reason. */
  readonly signal?: AbortSignal;
}

export interface ExploreRunOptions extends Omit<ExploreOptions, "resume"> {
  readonly resume?: Exploration;
}

/** Check a resumed search before a caller creates output or starts any arms. */
export function validateExplorationResume(
  plan: Experiment,
  options: Omit<ExploreOptions, "resume">,
  resume: Exploration,
): void {
  const budget = bounded("budget", options.budget ?? 256, MAX_BUDGET);
  bounded("parallel", options.parallel ?? 1, MAX_PARALLEL);
  const depth = bounded("depth", options.depth ?? 2, MAX_DEPTH);
  const variant = options.variant ?? "custom";
  const lone = [...new Set((options.alone ?? []).map(label))].sort(ordinal);
  if (resume.design.apiVersion !== V3 || resume.boundary === null || resume.registered === null) {
    throw new ValidationError(`Only a verified ${V3} exploration can be resumed`);
  }
  if (
    pythonJson(orderedDefinition(resume.design.definition()), "compact") !==
    pythonJson(orderedDefinition(plan.withHypothesis("redacted").definition()), "compact")
  ) {
    throw new ValidationError("Resume design differs from the current design");
  }
  if (options.target !== resume.design.target) {
    throw new ValidationError("Resume target differs from the current target");
  }
  if (variant !== resume.variant) {
    throw new ValidationError("Resume variant differs from the current variant");
  }
  if (depth !== resume.depth) {
    throw new ValidationError("Resume depth differs from the current depth");
  }
  if (pythonJson(lone) !== pythonJson(resume.boundary.alone)) {
    throw new ValidationError("Resume alone set differs from the current alone set");
  }
  const operations: ReadonlyMap<string, Capability> =
    options.operations instanceof Map
      ? options.operations
      : new Map(Object.entries(isObject(options.operations) ? options.operations : {}));
  const interventions: ReadonlyMap<string, Intervention> =
    options.interventions instanceof Map
      ? options.interventions
      : new Map(Object.entries(isObject(options.interventions) ? options.interventions : {}));
  const registered = registrations(operations, interventions);
  if (pythonJson(registered.document(), "compact") !== pythonJson(resume.registered.document(), "compact")) {
    throw new ValidationError("Resume registrations differ from the current registrations");
  }
  if (budget < resume.candidates.length) {
    throw new ValidationError(`Resume budget ${budget} is below its ${resume.candidates.length} candidates`);
  }
  if (options.work !== undefined && bounded("work", options.work, MAX_WORK) < resume.examined) {
    throw new ValidationError("Resume work cannot be below the saved proposal count");
  }
}

/**
 * Whether an abort left the control undecided. A record does not say who
 * aborted an arm, so the call cap and a scenario's own stop count too.
 */
function interrupted(found: Exploration): boolean {
  return found.control === "incomplete" && found.halt === "stop";
}

/** Items by the candidate that showed them, in order. */
function grouped<T extends { readonly after: number }>(items: readonly T[]): Map<number, T[]> {
  const groups = new Map<number, T[]>();
  for (const item of items) {
    const group = groups.get(item.after);
    if (group === undefined) groups.set(item.after, [item]);
    else group.push(item);
  }
  return groups;
}

function keys(value: unknown): string[] {
  if (value instanceof Map) return [...value.keys()].map(String);
  return isObject(value) ? Object.keys(value) : [];
}

/**
 * Search the faults plan allows for minimal sets that violate its checks.
 *
 * Runs the control arms of plan's trials once; they must pass and list the
 * calls, and plan's own treatments, which are not candidates, do not run. Each
 * candidate replaces the plan's faults with exact faults, one per call it
 * targets (operation, agent and invocation), and keeps everything else. A
 * candidate that passes is extended, up to depth faults, by the calls every
 * one of its treatments made after its last injection. Calls that only some
 * arms made are recorded in varied instead. At most budget candidates run;
 * supersets of a violation are skipped. A perturb.dev/v3alpha1 search also
 * ends before it records a candidate that would take its compact explore.json
 * past RECORD_LIMIT, which a reader reads at most; that candidate and the sets
 * after it are omitted by size. Its record states the registered operations
 * and kinds and the manifest, with the rules of a run's. A fault on an
 * operation of alone, such as a model an adapter observes, is tried only by
 * itself, so one search tries the model's faults alone and combines the
 * tools'.
 */
export async function exploreVerified(
  plan: Experiment,
  scenario: Scenario,
  options: ExploreRunOptions,
): Promise<Exploration> {
  const manifest = checkManifest(options.manifest ?? {});
  // An interrupted baseline has nothing to continue: the search starts again.
  const resume = options.resume !== undefined && interrupted(options.resume) ? undefined : options.resume;
  const provenance = resume !== undefined ? { ...resume.manifest } : { ...environment(), ...manifest };
  if (Object.keys(options.manifest ?? {}).length > 0 && plan.apiVersion !== V3) {
    throw new ValidationError(`Only a ${V3} exploration records a manifest`);
  }
  const lone = [...new Set((options.alone ?? []).map(label))].sort(ordinal);
  if (lone.length > 0 && plan.apiVersion !== V3) {
    throw new ValidationError(`Only a ${V3} exploration records the operations it tries alone`);
  }
  const depth = bounded("depth", options.depth ?? 2, MAX_DEPTH);
  const budget = bounded("budget", options.budget ?? 256, MAX_BUDGET);
  const work = options.work === undefined ? (options.resume?.work ?? null) : bounded("work", options.work, MAX_WORK);
  if (work !== null && plan.apiVersion !== V3) {
    throw new ValidationError(`Only a ${V3} exploration records a work budget`);
  }
  const parallel = bounded("parallel", options.parallel ?? 1, MAX_PARALLEL);
  if (plan.sampling === "independent") throw new ValidationError(SAMPLED);
  if (plan.profile !== null) throw new ValidationError(PROFILED);
  if (keys(options.interventions).length > MAX_KINDS) {
    throw new ValidationError(`A search registers at most ${MAX_KINDS} custom kinds, the most its record lists`);
  }
  const variant = options.variant ?? "custom";
  const requested = options.stop ?? ((): boolean => false);
  // A stop latches, so arms in flight and the search agree on it.
  let halted = false;
  const stop = (): boolean => (halted ||= killed() || requested());
  const operations: ReadonlyMap<string, Capability> =
    options.operations instanceof Map
      ? options.operations
      : new Map(Object.entries(isObject(options.operations) ? options.operations : {}));
  const unknown = lone.find((name) => !operations.has(name));
  if (unknown !== undefined) throw new ValidationError(`Operation '${unknown}' is tried alone but not registered`);
  const single: ReadonlySet<string> = new Set(lone);
  const settings: RunOptions = {
    target: options.target,
    operations: options.operations,
    variant,
    stop,
    ...(options.evaluators !== undefined ? { evaluators: options.evaluators } : {}),
    ...(options.interventions !== undefined ? { interventions: options.interventions } : {}),
    ...(options.signal !== undefined ? { signal: options.signal } : {}),
  };
  const v3 = plan.apiVersion === V3;
  if (options.resume !== undefined) validateExplorationResume(plan, options, options.resume);
  settings.signal?.throwIfAborted();
  if (resume !== undefined && (resume.complete || resume.control !== "passed")) return resume;

  const execute = async (
    design: Experiment,
    controls = false,
    signal = settings.signal,
  ): Promise<[Verdict, readonly Trial[], ArmFacts[]]> => {
    const facts: ReadonlyMap<number, Facts>[] = [];
    const result = await runArms(design, scenario, { ...settings, stop, ...(signal !== undefined ? { signal } : {}) }, facts, controls);
    if (facts.length !== result.results.length) throw new Error("Every row keeps the facts of its calls");
    return [result.verdict, result.results, result.results.map((row, n) => [row, facts[n] as ReadonlyMap<number, Facts>])];
  };

  let baseline: readonly Trial[];
  let controls: readonly ArmFacts[] = [];
  let control: Verdict;
  if (resume === undefined) {
    // The definition's own treatments are not candidates, and one that ended
    // its run would keep the later controls from running (#54).
    [, baseline, controls] = await execute(plan, true);
    const outcomes = new Set(controls.map(([row]) => row.outcome));
    control = outcomes.has("Failed")
      ? "violation"
      : controls.length === plan.trials && outcomes.size === 1 && outcomes.has("Passed")
        ? "passed"
        : "incomplete";
  } else {
    baseline = resume.boundary?.baseline ?? [];
    control = resume.control;
  }
  const kinds = keys(options.interventions).sort(ordinal);
  const stated = v3
    ? registrations(
        operations,
        options.interventions instanceof Map
          ? options.interventions
          : new Map(Object.entries(isObject(options.interventions) ? options.interventions : {})),
      )
    : null;
  // The phases of the registered kinds, which a perturb.dev/v3alpha1 search
  // uses to put a second effect on a call that its last one continued.
  const phases = stated !== null ? stated.kinds : null;
  const search = new Search(effects(plan, kinds, phases), single, work);
  const varied: VariedCall[] = [];
  const calls: SearchedCall[] = [];
  const extended: Extension[] = [];

  const frontier = (after: number, from: readonly ArmFacts[]): [Site[], SearchedCall[], VariedCall[]] => {
    const [every, some] = sites(from, operations, phases, plan.timed);
    return [
      every,
      every.map((s) => searched(after, s)),
      some.map(([s, n]) => new VariedCall(after, s.operation, s.agent, s.invocation, n)),
    ];
  };
  const parts = (found: readonly SearchedCall[], others: readonly VariedCall[]): number =>
    found.reduce((total, c) => total + sizeOf(c.document()), 0) +
    others.reduce((total, v) => total + sizeOf(v.document()), 0);
  const extend = (
    prefix: readonly Fault[],
    every: readonly Site[],
    found: readonly SearchedCall[],
    others: readonly VariedCall[],
  ): void => {
    for (const other of others) varied.push(other);
    for (const call of found) calls.push(call);
    if (every.length > 0) search.add(prefix, every);
  };

  const blocked = blockers(plan);
  const facts = plan.facts.length > 0;
  const candidates: Candidate[] = [];
  // The compact explore.json the search has recorded so far, with its counts
  // at their widest: a v3alpha1 search stops before a candidate would take it
  // past what a reader reads (#62).
  let used = 0;
  if (v3) {
    const empty = boundaryOf(baseline, [], [], [], new Search([]), 0, 0, 0, 0, lone);
    const skeleton = new Exploration(
      plan,
      variant,
      depth,
      budget,
      control,
      [],
      false,
      [],
      empty,
      [],
      stated,
      provenance,
      work,
    );
    used = sizeOf(skeleton.document()) - 1 + DIGITS;
  }
  const grown = (faults: readonly Fault[], verdict: CandidateVerdict): boolean =>
    verdict === "passed" && faults.length < depth && !faults.some((f) => triedAlone(f, plan, single));
  const added = (
    candidate: Candidate,
    number: number,
    found: readonly SearchedCall[],
    others: readonly VariedCall[],
    later: Extension | null,
  ): number =>
    sizeOf(candidateDocument(candidate, true, facts)) +
    (candidate.verdict === "violation" ? sizeOf(number) : 0) +
    parts(found, others) +
    (later !== null ? sizeOf(extensionDocument(later, facts)) : 0);
  let sized = false;
  if (resume === undefined && control === "passed") {
    const [every, found, others] = frontier(0, controls);
    used += parts(found, others);
    extend([], every, found, others);
  } else if (resume !== undefined) {
    const boundary = resume.boundary as Boundary;
    const listed = grouped(boundary.calls);
    const some = grouped(resume.varied);
    const rows = new Map(boundary.extended.map((item) => [item.after, item]));
    const replay = (after: number, prefix: readonly Fault[]): void => {
      const found = listed.get(after) ?? [];
      const every = found.map(
        (call) =>
          new Site(
            call.operation,
            call.agent,
            call.invocation,
            call.capability,
            call.committed,
            call.concurrent,
            new Set(call.offers),
            call.ordinal,
            call.phase,
          ),
      );
      extend(prefix, every, found, some.get(after) ?? []);
    };
    used += parts(listed.get(0) ?? [], some.get(0) ?? []);
    replay(0, []);
    for (const [index, candidate] of resume.candidates.entries()) {
      const number = index + 1;
      const proposal = search.next();
      if (proposal === null || !sameFaults(candidate.faults, proposal)) {
        throw new ValidationError(`Resume candidate ${number} is not the next proposed fault set`);
      }
      const later = rows.get(number) ?? null;
      const size = added(candidate, number, listed.get(number) ?? [], some.get(number) ?? [], later);
      // The budget is part of the record: with more digits, the uninterrupted
      // search can end before a candidate that the saved one had room for.
      if (used + size > SEARCH_LIMIT.bytes) {
        sized = true;
        break;
      }
      used += size;
      if (!search.commit(candidate.faults, candidate.verdict)) {
        throw new ValidationError(`Resume candidate ${number} is a superset of an earlier finding`);
      }
      candidates.push(candidate);
      if (grown(candidate.faults, candidate.verdict)) replay(number, candidate.faults);
      if (later !== null) extended.push(later);
    }
  }

  type Ran = Awaited<ReturnType<typeof execute>>;
  interface Flight {
    readonly faults: Fault[];
    /** The result, null when the stop interrupted it, or undefined when it threw. */
    readonly result: Promise<Ran | null | undefined>;
  }
  const cancelled = new AbortController();
  const signal =
    settings.signal === undefined ? cancelled.signal : AbortSignal.any([settings.signal, cancelled.signal]);
  let failure: { readonly error: unknown } | null = null;
  const start = async (faults: readonly Fault[]): Promise<Ran | null | undefined> => {
    try {
      const ran = await execute(plan.derive({ faults }), false, signal);
      // An arm the stop ended says nothing about its faults. A deadline or an
      // infrastructure error is a result even while a stop holds, and so is an
      // abort when none does.
      return ran[1].some((row) => row.issues.length === 1 && row.issues[0] === "aborted") && stop() ? null : ran;
    } catch (error) {
      failure ??= { error };
      cancelled.abort(error);
      return undefined;
    }
  };
  // Proposals in flight, in proposal order. The first commits as soon as it
  // completes, and its place is filled without waiting for the others.
  const flights: Flight[] = [];
  try {
    while (control === "passed" && !sized && candidates.length < budget) {
      settings.signal?.throwIfAborted();
      // The next candidate's turn, which a serial search would start now. What
      // already ran ahead of it is speculative, so a stop drops it.
      const ahead = flights[0];
      if (ahead !== undefined && stop()) break;
      while (flights.length < Math.min(parallel, budget - candidates.length) && !stop()) {
        const proposal = search.next(v3 && flights.length > 0, () => v3 && search.pageEnd && stop());
        if (proposal === null) break;
        flights.push({ faults: proposal, result: start(proposal) });
      }
      const flight = flights[0];
      if (flight === undefined) break;
      const result = await flight.result;
      settings.signal?.throwIfAborted();
      if (failure !== null) throw (failure as { readonly error: unknown }).error;
      flights.shift();
      const faults = flight.faults;
      if (search.discardIfSuperset(faults)) continue;
      if (result === null || result === undefined) break;
      const [outcome, rows, ran] = result;
      const treatments = treatmentsOf(rows, faults.length, blocked);
      const verdict: CandidateVerdict =
        treatments.failed > 0
          ? "violation"
          : outcome === "passed"
            ? "passed"
            : ineffective(rows, plan.trials)
              ? "ineffective"
              : "incomplete";
      const issues = [...new Set(rows.filter((row) => row.outcome !== "Passed").flatMap((row) => row.issues))];
      const candidate = new Candidate(
        faults,
        verdict,
        issues,
        evidenceOf(verdict, rows, faults.length, blocked),
        treatments,
        v3 ? exposures(rows, faults.length) : [],
        v3 ? exposedCount(rows, faults.length) : 0,
      );
      const number = candidates.length + 1;
      const grows = grown(faults, verdict);
      const [every, found, others] = grows
        ? frontier(
            number,
            ran.filter(([row]) => row.arm === "treatment"),
          )
        : [[], [], []];
      const later =
        grows && v3 && plan.trials > 1
          ? new Extension(
              number,
              rows.filter((row) => row.trial > 1),
            )
          : null;
      if (v3) {
        const size = added(candidate, number, found, others, later);
        if (used + size > SEARCH_LIMIT.bytes) {
          sized = true;
          break;
        }
        used += size;
      }
      if (!search.commit(faults, verdict)) {
        throw new Error("A proposal changed from eligible to a superset during its ordered commit");
      }
      candidates.push(candidate);
      if (grows) {
        extend(faults, every, found, others);
        if (later !== null) extended.push(later);
      }
      options.progress?.(candidates.length);
    }
  } finally {
    // Work past the cut has no effect on the record; it is cancelled and joined.
    if (flights.length > 0) cancelled.abort();
    await Promise.all(flights.map((flight) => flight.result));
  }
  settings.signal?.throwIfAborted();
  const over = candidates.length >= budget;
  const pending = control === "passed" ? search.drain(v3 ? stop : undefined) : 0;
  const halt = search.halt(control, baseline, pending, over, sized);
  const complete = control === "passed" && halt === null;
  const boundary = v3
    ? boundaryOf(
        baseline,
        extended,
        calls,
        candidates,
        search,
        varied.length,
        over ? pending : 0,
        over || sized ? 0 : pending,
        sized ? pending : 0,
        lone,
      )
    : null;
  return new Exploration(
    plan,
    variant,
    depth,
    budget,
    control,
    candidates,
    complete,
    varied,
    boundary,
    baseline,
    stated,
    v3 ? provenance : {},
    work,
    v3 ? halt : null,
    search.cut === "stop" ? search.examined : null,
    search.examined,
  );
}
