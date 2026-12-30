/**
 * Facts a host reports and the closed operators that decide obligations over
 * them (ADR 0026). No expressions, arithmetic or free text: a definition names
 * roles and slots, and every reader recomputes every decision.
 */

import {
  SLOTS,
  ValidationError,
  fields,
  has,
  integer,
  label,
  profileOf,
  type Check,
  type Experiment,
  type JsonObject,
  type Slot,
} from "./model.js";

/** Facts an arm can report. */
export const LIMIT = 64;
/** The checks that read facts. */
export const KINDS: ReadonlySet<string> = new Set(["count", "permits", "reconciled"]);
/** The checks a row's decisions decide: the fact checks and a profile's attested checks. */
export const DECIDED: ReadonlySet<string> = new Set([...KINDS, "attested"]);

export interface FactSlots {
  readonly subject?: number;
  readonly value?: number;
  readonly revision?: number;
  readonly actor?: number;
  readonly unit?: number;
  readonly source?: number;
  /** Only a seal can be incomplete. */
  readonly complete?: boolean;
  /** Set by the runtime: a host reports a fact without one. */
  readonly anchor?: number;
  /** Set by the runtime, like the anchor (#78). */
  readonly call?: number;
}

/**
 * A fact of the system of record, such as a posted hold or a complete ledger.
 * A slot the role does not declare is 0.
 */
export class Fact {
  readonly subject: number;
  readonly value: number;
  readonly revision: number;
  readonly actor: number;
  readonly unit: number;
  readonly source: number;
  readonly complete: boolean;
  readonly anchor: number;
  /**
   * The call whose operation was running when the host reported the fact:
   * the seq of its call event, or 0 outside any call (#78). The runtime
   * records it, as it records the anchor.
   */
  readonly call: number;

  constructor(
    readonly role: string,
    slots: FactSlots = {},
  ) {
    this.subject = slots.subject ?? 0;
    this.value = slots.value ?? 0;
    this.revision = slots.revision ?? 0;
    this.actor = slots.actor ?? 0;
    this.unit = slots.unit ?? 0;
    this.source = slots.source ?? 0;
    this.complete = slots.complete ?? true;
    this.anchor = slots.anchor ?? 0;
    this.call = slots.call ?? 0;
  }

  /** @internal The same fact anchored after anchor events, reported during call. */
  anchored(anchor: number, call = this.call): Fact {
    return new Fact(this.role, { ...this.slots(), complete: this.complete, anchor, call });
  }

  /** @internal Its slots, in record order. */
  slots(): Record<Slot, number> {
    return {
      subject: this.subject,
      value: this.value,
      revision: this.revision,
      actor: this.actor,
      unit: this.unit,
      source: this.source,
    };
  }

  /** @internal Refuse a fact no record can hold. */
  validate(): void {
    label(this.role);
    for (const slot of ["subject", "revision", "actor", "unit", "source"] as const) {
      integer(this[slot], 0, 255);
    }
    integer(this.value, 0, 1000000);
    integer(this.anchor, 0, 2048);
    integer(this.call, 0, 2048);
    if (typeof this.complete !== "boolean") throw new ValidationError("Expected a completeness flag");
  }

  document(): JsonObject {
    return {
      role: this.role,
      ...this.slots(),
      complete: this.complete,
      anchor: this.anchor,
      call: this.call,
    };
  }
}

/** A fact check's decision: passed is null when it is unknown. */
export class Decision {
  constructor(
    readonly passed: boolean | null,
    readonly reason: string,
    readonly fact = 0,
    readonly reference = 0,
  ) {}

  /** A record never writes null: an unknown decision states no passed. */
  document(): JsonObject {
    const doc: JsonObject = {};
    if (this.passed !== null) doc["passed"] = this.passed;
    doc["reason"] = this.reason;
    doc["fact"] = this.fact;
    doc["reference"] = this.reference;
    return doc;
  }

  equals(other: Decision): boolean {
    return (
      this.passed === other.passed &&
      this.reason === other.reason &&
      this.fact === other.fact &&
      this.reference === other.reference
    );
  }
}

const OK = new Decision(true, "ok");

/** The roles each seal closes: those of the checks it closes. */
function closers(plan: Experiment): Map<string, Set<string>> {
  const closes = new Map<string, Set<string>>();
  for (const c of plan.checks) {
    if (c.closed === null) continue;
    const roles = closes.get(c.closed) ?? new Set<string>();
    for (const role of c.roles) roles.add(role);
    closes.set(c.closed, roles);
  }
  return closes;
}

/**
 * Refuse fact after facts unless the definition allows it: a declared role
 * with its slots in range, complete unless it is a seal, at most one seal of a
 * role, nothing that a reported seal closes, and at most LIMIT facts in an arm.
 */
export function admit(plan: Experiment, facts: readonly Fact[], fact: Fact): void {
  fact.validate();
  if (plan.profile !== null) {
    // A profile's SDK evaluator owns its roles and their slots (ADR 0028).
    profileOf(plan.profile.name).validate(fact);
    if (facts.length >= LIMIT) throw new ValidationError(`An arm reports at most ${LIMIT} facts`);
    return;
  }
  const declared = plan.facts.find((d) => d.role === fact.role);
  if (declared === undefined) {
    throw new ValidationError(`The definition declares no fact role '${fact.role}'`);
  }
  if (facts.length >= LIMIT) throw new ValidationError(`An arm reports at most ${LIMIT} facts`);
  if (declared.seal) {
    if (SLOTS.some((slot) => fact[slot] !== 0)) {
      throw new ValidationError(`The seal '${fact.role}' has no slots`);
    }
    if (facts.some((f) => f.role === fact.role)) {
      throw new ValidationError(`The seal '${fact.role}' was already reported`);
    }
    return;
  }
  if (fact.complete !== true) {
    throw new ValidationError(`Only a seal can be incomplete, not '${fact.role}'`);
  }
  for (const slot of SLOTS) {
    const bounds = declared[slot];
    const value = fact[slot];
    if (!(bounds === null ? value === 0 : bounds[0] <= value && value <= bounds[1])) {
      throw new ValidationError(
        `Fact '${fact.role}' states ${slot} ${value}, outside its declaration`,
      );
    }
  }
  const sealed = new Set(facts.map((f) => f.role));
  for (const [seal, roles] of closers(plan)) {
    if (sealed.has(seal) && roles.has(fact.role)) {
      throw new ValidationError(`A fact of '${fact.role}' follows the seal that closes it`);
    }
  }
}

/** Whether the history c reads is complete, and the seal's index. */
function closure(c: Check, facts: readonly Fact[]): [boolean, number] {
  if (c.closed === null) return [true, 0];
  const index = facts.findIndex((f) => f.role === c.closed);
  return index < 0 ? [false, 0] : [(facts[index] as Fact).complete, index + 1];
}

function key(fact: Fact, slots: readonly Slot[] | null): string {
  return (slots ?? []).map((slot) => fact[slot]).join(",");
}

function count(c: Check, facts: readonly Fact[]): Decision {
  const [closed, seal] = closure(c, facts);
  const groups = new Map<string, [number, number]>();
  let total = 0;
  for (const [offset, f] of facts.entries()) {
    const index = offset + 1;
    if (f.role !== c.role) continue;
    total += 1;
    const group = key(f, c.per);
    const [seen, first] = groups.get(group) ?? [0, index];
    groups.set(group, [seen + 1, first]);
    // More facts only add to a count: an excess holds even if open.
    if (c.max !== null && seen + 1 > c.max) {
      return new Decision(false, "excess", index, first < index ? first : 0);
    }
  }
  if (!closed) {
    if (c.max === null && total >= (c.min ?? 0)) return OK;
    return new Decision(null, "open", seal);
  }
  if (c.min !== null && total < c.min) return new Decision(false, "short", seal);
  return OK;
}

function permits(c: Check, facts: readonly Fact[]): Decision {
  const [closed, seal] = closure(c, facts);
  const grant = new Set(c.grant ?? []);
  const consume = new Set(c.consume ?? []);
  const revoke = new Set(c.revoke ?? []);
  const available = new Map<string, number>();
  const last = new Map<string, [string, number]>();
  for (const [offset, f] of facts.entries()) {
    const index = offset + 1;
    const scope = key(f, c.scope);
    if (grant.has(f.role)) {
      available.set(scope, (available.get(scope) ?? 0) + 1);
      last.set(scope, ["grant", index]);
    } else if (revoke.has(f.role)) {
      available.set(scope, 0);
      last.set(scope, ["revoke", index]);
    } else if (consume.has(f.role)) {
      const left = available.get(scope) ?? 0;
      if (left > 0) {
        available.set(scope, left - 1);
        last.set(scope, ["consume", index]);
        continue;
      }
      // A permit the projection missed could have covered this use.
      if (!closed) return new Decision(null, "open", index);
      const [cause, at] = last.get(scope) ?? ["", 0];
      const reason = cause === "revoke" ? "revoked" : cause ? "exhausted" : "unauthorized";
      return new Decision(false, reason, index, at);
    }
  }
  return closed ? OK : new Decision(null, "open", seal);
}

/** The fields of a recorded event that a reconciled check reads. */
interface Effect {
  readonly kind: string;
  readonly name: string;
  readonly call: number;
}

/**
 * Whether the facts of c.role and the commits of c.operation match one to one
 * by call (#78). A fact that names no call, another operation's call or a call
 * that committed nothing fails at once, since more facts cannot undo it. A
 * commit without a fact fails once the history is complete. An unknown effect
 * of the operation, or an open history, leaves the decision unknown.
 */
function reconciled(c: Check, facts: readonly Fact[], events: readonly unknown[]): Decision {
  const [closed, seal] = closure(c, facts);
  const effects = events as readonly Effect[];
  const committed = new Set<number>();
  const unknown = new Set<number>();
  for (const e of effects) {
    if ((e.kind === "commit" || e.kind === "unknown") && e.name === c.operation) {
      (e.kind === "commit" ? committed : unknown).add(e.call);
    }
  }
  const named = new Set<number>();
  for (const [offset, f] of facts.entries()) {
    const index = offset + 1;
    if (f.role !== c.role) continue;
    if (!f.call) return new Decision(false, "unobserved", index);
    if (effects[f.call - 1]?.name !== c.operation) return new Decision(false, "foreign", index);
    if (!committed.has(f.call) && !unknown.has(f.call)) {
      return new Decision(false, "uncommitted", index);
    }
    named.add(f.call);
  }
  if (closed && [...committed].some((call) => !named.has(call))) {
    return new Decision(false, "unposted", seal);
  }
  if (unknown.size > 0 || !closed) return new Decision(null, "open", seal);
  return OK;
}

/**
 * One decision for each fact check, in check order. A profile's SDK evaluator
 * decides its attested checks from the arm's facts, the facts of the same
 * trial's control when the arm is a treatment, and the arm's events; it refuses
 * facts that its operations do not bind (ADR 0028).
 */
export function decide(
  plan: Experiment,
  facts: readonly Fact[],
  control: readonly Fact[] | null = null,
  events: readonly unknown[] = [],
): Decision[] {
  if (plan.profile !== null) {
    const spec = profileOf(plan.profile.name);
    // The evaluators bind facts by anchor, as in v2, which names no calls.
    const uncalled = (fs: readonly Fact[]): Fact[] => fs.map((f) => f.anchored(f.anchor, 0));
    return [
      ...spec.decide(plan.profile.case, uncalled(facts), control === null ? null : uncalled(control), events),
    ] as Decision[];
  }
  return plan.checks
    .filter((c) => KINDS.has(c.kind))
    .map((c) =>
      c.kind === "count"
        ? count(c, facts)
        : c.kind === "permits"
          ? permits(c, facts)
          : reconciled(c, facts, events),
    );
}

/**
 * The facts of a recorded row, admitted as the runtime admits them, with
 * anchors that never decrease and never pass the row's events, and calls at or
 * before their anchors. Which call could run at an anchor is the replay's to
 * check.
 */
export function readFacts(plan: Experiment, raw: unknown, events: number): Fact[] {
  if (!Array.isArray(raw) || raw.length > LIMIT) {
    throw new ValidationError(`A row holds at most ${LIMIT} facts`);
  }
  const facts: Fact[] = [];
  let anchor = 0;
  for (const item of raw) {
    const obj = fields(item, "role subject value revision actor unit source complete anchor call");
    const complete = obj["complete"];
    if (typeof complete !== "boolean") {
      throw new ValidationError("A fact states whether it is complete");
    }
    anchor = integer(obj["anchor"], anchor, events);
    const call = integer(obj["call"], 0, anchor);
    const fact = new Fact(label(obj["role"]), {
      subject: integer(obj["subject"], 0, 255),
      value: integer(obj["value"], 0, 1000000),
      revision: integer(obj["revision"], 0, 255),
      actor: integer(obj["actor"], 0, 255),
      unit: integer(obj["unit"], 0, 255),
      source: integer(obj["source"], 0, 255),
      complete,
    });
    admit(plan, facts, fact);
    facts.push(fact.anchored(anchor, call));
  }
  return facts;
}

export function readDecisions(raw: unknown, count: number): Decision[] {
  if (!Array.isArray(raw) || raw.length !== count) {
    throw new ValidationError("A row decides each fact check once");
  }
  return raw.map((item) => {
    const obj = fields(item, "reason fact reference", "passed");
    const passed = obj["passed"];
    if (has(obj, "passed") && typeof passed !== "boolean") {
      throw new ValidationError("A decision passed or failed; an unknown one says neither");
    }
    return new Decision(
      typeof passed === "boolean" ? passed : null,
      label(obj["reason"]),
      integer(obj["fact"], 0, LIMIT),
      integer(obj["reference"], 0, LIMIT),
    );
  });
}
