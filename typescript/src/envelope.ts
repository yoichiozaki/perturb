/**
 * The perturb.dev/v2 semantic envelope: one case of a semantic profile, run on
 * the native arm scheduler, its record and the reader that recomputes it, and
 * the search over a declared catalog of transformations. Ports Python's
 * semantics.py (SemanticPlan, SemanticRun, run_semantic) and
 * semantic_search.py, and .NET's Semantic and SemanticSearch.
 */

import {
  run,
  Tape,
  type Event,
  type Intervention,
  type Observation,
  type Session,
  type Trial,
  type Verdict,
} from "./engine.js";
import {
  Check,
  Experiment,
  ValidationError,
  VERSION,
  decode,
  fields,
  integer,
  isObject,
  label,
  utf8,
  type JsonObject,
} from "./model.js";
import { Decision, Fact } from "./obligations.js";
import { readDocument, same } from "./reader.js";
import { pythonJson } from "./report.js";
import { fault as caseFault, decide as judgeCase, spec as profileSpec } from "./semantics.js";

export const SEMANTIC = "perturb.dev/v2";
/** The largest v2 record a reader accepts, in bytes. */
export const SEMANTIC_LIMIT = 4 * 1024 * 1024;

/** A host's agent for one arm: it reports the arm's facts to the tape. */
export type SemanticScenario = (session: Session, tape: Tape) => Promise<void>;

export interface SemanticOptions {
  readonly variant?: string;
  /** The host's own agent; without it, the profile's built-in simulation runs the variant. */
  readonly scenario?: SemanticScenario;
  /** Exactly the profile's custom kinds: swap_subject for proposal.v1, none for the others. */
  readonly interventions?: ReadonlyMap<string, Intervention> | Readonly<Record<string, Intervention>>;
  /** Polled before each step of the arm; true stops it as Aborted. */
  readonly stop?: () => boolean;
  /** Cancels the run: the current arm stops and runSemantic rejects with the signal's reason. */
  readonly signal?: AbortSignal;
}

function refuse(message: string): never {
  throw new ValidationError(message);
}

/** One case of a semantic profile: the declared transformation and its trials. */
export class SemanticPlan {
  readonly case: string;

  constructor(
    readonly profile: string,
    value: string,
    readonly trials = 1,
    readonly seed = 0,
    readonly deadlineMs = 300000,
  ) {
    const named = label(value);
    if (!profileSpec(label(profile)).cases.includes(named)) {
      refuse("Case outside the declared semantic profile");
    }
    integer(trials, 1, 4);
    integer(seed, 0, 1000000);
    integer(deadlineMs, 100, 3600000);
    this.case = named;
  }

  document(): JsonObject {
    return {
      apiVersion: SEMANTIC,
      profile: this.profile,
      case: this.case,
      trials: this.trials,
      seed: this.seed,
      deadline_ms: this.deadlineMs,
    };
  }

  static parse(data: Uint8Array): SemanticPlan {
    if (data.length > 65536) refuse("Semantic design exceeds 64 KiB");
    return SemanticPlan.from(decode(utf8(data)));
  }

  /** @internal A decoded design. */
  static from(value: unknown): SemanticPlan {
    const obj = fields(value, "apiVersion profile case trials seed deadline_ms");
    if (obj["apiVersion"] !== SEMANTIC) refuse("Expected a v2 semantic design");
    const profile = label(obj["profile"]);
    const named = label(obj["case"]);
    return new SemanticPlan(
      profile,
      named,
      integer(obj["trials"], 1, 4),
      integer(obj["seed"], 0, 1000000),
      integer(obj["deadline_ms"], 100, 3600000),
    );
  }

  /** @internal The names of the profile's checks for this case, in order. */
  checks(): readonly string[] {
    return profileSpec(this.profile).checks(this.case);
  }

  /** @internal The same plan, field for field. */
  equals(other: SemanticPlan): boolean {
    return same(this.document(), other.document());
  }

  /** @internal The native definition the case runs as: its one rule and the profile's checks. */
  compile(): Experiment {
    const checks = this.checks().map(
      (name) => new Check("evaluator", null, null, null, null, null, null, null, name),
    );
    return new Experiment(
      this.case,
      this.profile,
      "redacted",
      [caseFault(this.profile, this.case)],
      checks,
      this.trials,
      this.seed,
      64,
      this.deadlineMs,
    );
  }

  /** @internal The profile's decisions for one arm. */
  judge(facts: readonly Fact[], control: readonly Fact[] | null, events: readonly Event[]): Decision[] {
    return judgeCase(this.profile, this.case, facts, control, events);
  }
}

/** The slot of a row's i-th fact: 64 for each arm, in record order. */
function slot(trial: number, arm: string, i: number): number {
  return ((trial - 1) * 2 + Number(arm === "treatment")) * 64 + i;
}

function parseFacts(raw: unknown, row: Trial): Fact[] {
  if (!Array.isArray(raw) || raw.length > 64) refuse("Invalid fact count");
  return raw.map((item: unknown, index) => {
    const obj = fields(item, "slot fact");
    if (integer(obj["slot"], 1, 512) !== slot(row.trial, row.arm, index + 1)) {
      refuse("An observation belongs to another slot");
    }
    const f = fields(obj["fact"], "role subject value revision actor unit source complete anchor");
    const complete = f["complete"];
    if (typeof complete !== "boolean") refuse("Expected a completeness flag");
    return new Fact(label(f["role"]), {
      subject: integer(f["subject"], 0, 255),
      value: integer(f["value"], 0, 1000000),
      revision: integer(f["revision"], 0, 255),
      actor: integer(f["actor"], 0, 255),
      unit: integer(f["unit"], 0, 255),
      source: integer(f["source"], 0, 255),
      complete,
      anchor: integer(f["anchor"], 0, 2048),
    });
  });
}

/** A row that ended before its evidence did: no projection of it is kept. */
function terminal(row: Trial): boolean {
  return (
    row.outcome === "Infrastructure Error" ||
    row.outcome === "Aborted" ||
    (row.issues.length === 1 && row.issues[0] === "unhandled")
  );
}

function count(data: Uint8Array, byte: number): number {
  let n = 0;
  for (const b of data) if (b === byte) n += 1;
  return n;
}

/** Refuse data longer than size bytes or with more braces, brackets or commas than allowed. */
function within(data: Uint8Array, size: number, braces: number, brackets: number, commas: number, message: string): void {
  if (
    data.length > size ||
    count(data, 0x7b) > braces ||
    count(data, 0x5b) > brackets ||
    count(data, 0x2c) > commas
  ) {
    refuse(message);
  }
}

/** A v2 record: the rows of a case, the facts each arm reported and the profile's decisions. */
export class SemanticRun {
  constructor(
    readonly design: SemanticPlan,
    readonly variant: string,
    readonly results: readonly Trial[],
    readonly facts: readonly (readonly Fact[])[],
    readonly decisions: readonly (readonly Decision[])[],
  ) {}

  get verdict(): Verdict {
    if (this.results.some((r) => r.outcome === "Failed")) return "violation";
    return this.results.length === 2 * this.design.trials && this.results.every((r) => r.outcome === "Passed")
      ? "passed"
      : "incomplete";
  }

  document(): JsonObject {
    return {
      apiVersion: SEMANTIC,
      design: this.design.document(),
      variant: this.variant,
      results: this.results.map((r, n) => ({
        trial: r.trial,
        arm: r.arm,
        outcome: r.outcome,
        issues: [...r.issues],
        events: r.events.map((e) => e.document()),
        // A v2 record names no calls (#78).
        facts: (this.facts[n] as readonly Fact[]).map((f, i) => {
          const { call: _, ...fact } = f.document();
          return { slot: slot(r.trial, r.arm, i + 1), fact };
        }),
        // A v2 record writes an unknown decision's passed as null.
        decisions: (this.decisions[n] as readonly Decision[]).map((d) => ({
          passed: d.passed,
          reason: d.reason,
          fact: d.fact,
          reference: d.reference,
        })),
      })),
      verdict: this.verdict,
    };
  }

  /** Read a run.json of perturb.dev/v2 and recompute every decision and issue in it. */
  static parse(data: Uint8Array): SemanticRun {
    within(data, SEMANTIC_LIMIT, 18000, 64, 100000, "Semantic record exceeds structural budget");
    return SemanticRun.read(decode(utf8(data)));
  }

  /** @internal A decoded record, within its structural budget. */
  static read(value: JsonObject): SemanticRun {
    const obj = fields(value, "apiVersion design variant results verdict");
    if (obj["apiVersion"] !== SEMANTIC) refuse("Expected a v2 semantic record");
    const plan = SemanticPlan.from(obj["design"]);
    const compiled = plan.compile();
    const rows = obj["results"];
    if (!Array.isArray(rows) || rows.length < 1 || rows.length > 8) refuse("Invalid semantic result count");
    const tapes: unknown[] = [];
    const basic = rows.map((item: unknown) => {
      const row = fields(item, "trial arm outcome issues events facts decisions");
      tapes.push(row["facts"]);
      return {
        trial: row["trial"],
        arm: row["arm"],
        outcome: row["outcome"],
        issues: row["issues"],
        events: row["events"],
        metrics: {},
      };
    });
    const base = readDocument({
      apiVersion: VERSION,
      name: plan.case,
      target: plan.profile,
      variant: obj["variant"],
      results: basic,
      design: compiled.definition(VERSION),
      manifest: {},
      verdict: obj["verdict"],
    });
    const evidence = base.results.map((row, n) => parseFacts(tapes[n], row));
    const verified = SemanticRun.build(plan, base.variant, base.results, evidence);
    if (!same(verified.document(), obj)) refuse("Semantic derivation differs from evidence");
    return verified;
  }

  /** @internal Judge each row from its facts and require the issues it recorded. */
  static build(
    plan: SemanticPlan,
    variant: string,
    rows: readonly Trial[],
    tapes: readonly (readonly Fact[])[],
  ): SemanticRun {
    const decisions: Decision[][] = [];
    const operations = profileSpec(plan.profile).operations;
    rows.forEach((row, i) => {
      if (
        row.events.some(
          (e) =>
            (e.kind === "call" && !operations.has(e.name)) ||
            (e.kind === "commit" && operations.get(e.name) !== "write"),
        )
      ) {
        refuse("Unexpected semantic operation");
      }
      const tape = tapes[i] as readonly Fact[];
      if (terminal(row)) {
        if (tape.length > 0) refuse("Terminal rows must discard incomplete projections");
        decisions.push([]);
        return;
      }
      const ds = plan.judge(tape, row.arm === "treatment" ? (tapes[i - 1] as readonly Fact[]) : null, row.events);
      const expected = ds.flatMap((d, j) =>
        d.passed === true ? [] : [`${d.passed === false ? "check" : "missing"}-${j + 1}`],
      );
      if (row.arm === "treatment" && !row.events.some((e) => e.rule !== 0)) expected.push("miss-1");
      if (expected.length !== row.issues.length || expected.some((issue, n) => issue !== row.issues[n])) {
        refuse("Semantic issues differ from evidence");
      }
      decisions.push(ds);
    });
    return new SemanticRun(plan, variant, rows, tapes, decisions);
  }
}

/** The tape of a v2 arm: at most 64 unanchored facts, each anchored after the events so far. */
class Collected extends Tape {
  readonly items: Fact[] = [];

  constructor(
    private readonly arm: Session,
    private readonly check: (fact: Fact) => void,
  ) {
    super(arm);
  }

  override add(fact: Fact): void {
    this.arm.guard();
    try {
      if (!(fact instanceof Fact) || fact.anchor !== 0 || fact.call !== 0 || this.items.length >= 64) {
        refuse("Expected at most 64 unanchored facts per arm");
      }
      fact.validate();
      this.check(fact);
      this.items.push(fact.anchored(this.arm.recorded()));
    } catch (error) {
      throw this.arm.fail(error);
    }
  }
}

function keys(value: SemanticOptions["interventions"]): string[] {
  if (value === undefined) return [];
  if (value instanceof Map) return [...value.keys()];
  if (isObject(value)) return Object.keys(value);
  throw new TypeError("Pass interventions as an object or a Map");
}

/** Run one case of a semantic profile: each arm's facts decide the profile's checks. */
export async function runSemantic(plan: SemanticPlan, options: SemanticOptions = {}): Promise<SemanticRun> {
  const spec = profileSpec(plan.profile);
  const variant = options.variant ?? "fixed";
  const scenario = options.scenario ?? null;
  const simulate = spec.simulate;
  if (scenario === null && (simulate === null || (variant !== "broken" && variant !== "fixed"))) {
    refuse("Select a built-in variant or register an SDK scenario");
  }
  const kinds = new Set(keys(options.interventions));
  const wanted = plan.profile === "proposal.v1" ? ["swap_subject"] : [];
  if (kinds.size !== wanted.length || wanted.some((kind) => !kinds.has(kind))) {
    refuse("Interventions must exactly match the semantic profile");
  }
  const tapes = new Map<string, readonly Fact[]>();
  const at = (trial: number, arm: string): string => `${trial} ${arm}`;
  // A missing tape is a defect, as Python's lookup raises KeyError: never judge an empty one instead.
  const tapeOf = (trial: number, arm: string): readonly Fact[] => {
    const tape = tapes.get(at(trial, arm));
    if (tape === undefined) throw new Error(`No facts were kept for trial ${trial} ${arm}`);
    return tape;
  };
  const execute = async (session: Session): Promise<Record<string, number>> => {
    const tape = new Collected(session, spec.validate);
    if (scenario !== null) await scenario(session, tape);
    else await (simulate as NonNullable<typeof simulate>)(session, tape, plan.case, variant === "fixed");
    tapes.set(at(session.number, session.treatment ? "treatment" : "control"), [...tape.items]);
    return {};
  };
  const evaluators = new Map(
    spec.checks(plan.case).map((name, index) => [
      name,
      (obs: Observation): boolean | null => {
        const control = obs.treatment ? tapeOf(obs.trial, "control") : null;
        return (plan.judge(tapeOf(obs.trial, obs.arm), control, obs.events)[index] as Decision).passed;
      },
    ]),
  );
  const base = await run(plan.compile(), execute, {
    target: plan.profile,
    operations: spec.operations,
    variant,
    evaluators,
    ...(options.interventions === undefined ? {} : { interventions: options.interventions }),
    ...(options.stop === undefined ? {} : { stop: options.stop }),
    ...(options.signal === undefined ? {} : { signal: options.signal }),
  });
  return SemanticRun.build(
    plan,
    variant,
    base.results,
    base.results.map((r) => (terminal(r) ? [] : tapeOf(r.trial, r.arm))),
  );
}

/** The transformations a catalog may name, in the order a search tries them. */
const ORDER = ["preserve", "change"];

function catalog(value: unknown): SemanticPlan[] {
  const obj = fields(value, "apiVersion profile cases trials seed deadline_ms");
  const cases = obj["cases"];
  if (
    obj["profile"] !== "policy.v1" ||
    !Array.isArray(cases) ||
    cases.length > 2 ||
    cases.some((c) => typeof c !== "string" || !ORDER.includes(c)) ||
    new Set(cases).size !== cases.length
  ) {
    refuse("Expected distinct policy.v1 transformations");
  }
  const { cases: _, ...rest } = obj;
  const plans = ORDER.map((c) => SemanticPlan.from({ ...rest, case: c }));
  return plans.filter((p) => cases.includes(p.case));
}

function ended(result: SemanticRun): boolean {
  const last = result.results[result.results.length - 1] as Trial;
  return last.outcome === "Infrastructure Error" || last.outcome === "Aborted";
}

/** Whether every treatment of a run took its transformation and its first decision passed. */
function observed(result: SemanticRun): boolean {
  if (result.results.length !== 2 * result.design.trials) return false;
  return result.results.every((row, n) => {
    if (n % 2 === 0) return true;
    const ds = result.decisions[n] as readonly Decision[];
    return ds.length > 0 && ds[0]?.passed === true && row.events.some((e) => e.rule !== 0);
  });
}

/** A search over a catalog's transformations: the cases it ran, within its budget, and what each showed. */
export class SemanticSearch {
  constructor(
    readonly plans: readonly SemanticPlan[],
    readonly variant: string,
    readonly budget: number,
    readonly runs: readonly SemanticRun[],
  ) {}

  private statuses(): string[] {
    return this.runs.map((r) => (observed(r) && r.verdict !== "incomplete" ? r.verdict : "unknown"));
  }

  get verdict(): Verdict {
    const statuses = this.statuses();
    if (statuses.includes("violation")) return "violation";
    return this.plans.length > 0 && statuses.filter((s) => s === "passed").length === this.plans.length
      ? "passed"
      : "incomplete";
  }

  document(): JsonObject {
    const statuses = this.statuses();
    const tally = (status: string): number => statuses.filter((s) => s === status).length;
    const stopped = this.runs.length > 0 && ended(this.runs[this.runs.length - 1] as SemanticRun);
    return {
      apiVersion: SEMANTIC,
      variant: this.variant,
      budget: this.budget,
      plans: this.plans.map((p) => p.document()),
      runs: this.runs.map((r) => r.document()),
      eligible: this.plans.length,
      attempted: this.runs.length,
      observed: this.runs.filter(observed).length,
      passed: tally("passed"),
      violated: tally("violation"),
      unknown: tally("unknown"),
      omitted: this.plans.slice(this.runs.length).map((p) => ({
        case: p.case,
        reason: stopped ? "stopped" : "budget",
      })),
      verdict: this.verdict,
    };
  }

  /** The plans of the runs that violated their profile: each reproduces its finding. */
  get findings(): SemanticPlan[] {
    const statuses = this.statuses();
    return this.runs.filter((_, n) => statuses[n] === "violation").map((r) => r.design);
  }

  /** Read an explore.json of perturb.dev/v2 and recompute each run and the search's tally. */
  static parse(data: Uint8Array): SemanticSearch {
    within(data, 2 * SEMANTIC_LIMIT + 65536, 36100, 140, 201000, "Semantic search exceeds structural budget");
    const doc = fields(
      decode(utf8(data)),
      "apiVersion variant budget plans runs eligible attempted observed passed violated unknown omitted verdict",
    );
    const raw = doc["plans"];
    const records = doc["runs"];
    if (!Array.isArray(raw) || !Array.isArray(records) || raw.length > 2 || records.length > 2) {
      refuse("Invalid semantic search size");
    }
    const plans = raw.map((p: unknown) => SemanticPlan.from(p));
    const first = plans[0];
    if (first !== undefined) {
      const { case: _, ...rest } = first.document();
      const declared = catalog({ ...rest, cases: plans.map((p) => p.case) });
      if (declared.length !== plans.length || declared.some((p, n) => !p.equals(plans[n] as SemanticPlan))) {
        refuse("Inconsistent case catalog");
      }
    }
    const variant = label(doc["variant"]);
    const budget = integer(doc["budget"], 1, 2);
    // Python reads each run again from its compact JSON text: the budget applies to that text,
    // and the decoded value is the same, so the run is read from it directly.
    const runs = records.map((r: unknown) => {
      within(
        new TextEncoder().encode(pythonJson(r, "compact")),
        SEMANTIC_LIMIT,
        18000,
        64,
        100000,
        "Semantic record exceeds structural budget",
      );
      if (!isObject(r)) refuse("Expected a JSON object");
      return SemanticRun.read(r);
    });
    validate(plans, variant, budget, runs);
    const result = new SemanticSearch(plans, variant, budget, runs);
    if (!same(result.document(), doc)) refuse("Invalid semantic search report");
    return result;
  }
}

function validate(
  plans: readonly SemanticPlan[],
  variant: string,
  budget: number,
  runs: readonly SemanticRun[],
): void {
  const due = Math.min(budget, plans.length);
  if ((variant !== "broken" && variant !== "fixed") || runs.length > due) refuse("Invalid semantic search");
  if (
    runs.some(
      (r, i) =>
        !r.design.equals(plans[i] as SemanticPlan) ||
        r.variant !== variant ||
        (i > 0 && ended(runs[i - 1] as SemanticRun)),
    )
  ) {
    refuse("Search evidence belongs to another case");
  }
  if (runs.length < due && !(runs.length > 0 && ended(runs[runs.length - 1] as SemanticRun))) {
    refuse("Missing candidate");
  }
}

export interface SemanticSearchOptions {
  readonly variant?: string;
  /** Run at most this many transformations, 1 or 2. */
  readonly budget?: number;
  readonly stop?: () => boolean;
  readonly signal?: AbortSignal;
}

/** Run a catalog's transformations in order, within the budget, until one ends its run early. */
export async function exploreSemantic(data: Uint8Array, options: SemanticSearchOptions = {}): Promise<SemanticSearch> {
  const variant = options.variant ?? "fixed";
  const budget = options.budget ?? 2;
  if (data.length > 65536 || (variant !== "broken" && variant !== "fixed")) refuse("Invalid catalog or variant");
  integer(budget, 1, 2);
  const plans = catalog(decode(utf8(data)));
  const runs: SemanticRun[] = [];
  for (const plan of plans.slice(0, budget)) {
    const result = await runSemantic(plan, {
      variant,
      ...(options.stop === undefined ? {} : { stop: options.stop }),
      ...(options.signal === undefined ? {} : { signal: options.signal }),
    });
    runs.push(result);
    if (ended(result)) break;
  }
  return new SemanticSearch(plans, variant, budget, runs);
}
