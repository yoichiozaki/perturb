/** policy.v1: ordered, revision-specific citation support and paired decisions. */

import type { Session, Tape } from "./engine.js";
import { ValidationError } from "./model.js";
import { Decision, Fact, type FactSlots } from "./obligations.js";

/** A cited edition: its source and revision, as "source:revision". */
type Key = string;

const QUERY = new Fact("query", { subject: 1, value: 30, actor: 1, unit: 1 });
const OK = new Decision(true, "ok");
const P7 = "7:2";
const OLD = "7:1";
const P8 = "8:1";
const P9 = "9:1";
const OTHER = "9:2";
const PRIVATE = "10:1";

interface Rule {
  readonly subject: number;
  readonly predicate: string;
  readonly value: number;
  readonly unit: number;
  readonly start: number;
  readonly through: number;
  readonly clearance: number;
}

function rule(
  subject: number,
  predicate: string,
  value: number,
  unit: number,
  start: number,
  through: number,
  clearance: number,
): Rule {
  return { subject, predicate, value, unit, start, through, clearance };
}

// Verifier only. P9 has two alternative editions, not a last-write-wins rule.
const WORLD: ReadonlyMap<Key, Rule> = new Map([
  [P7, rule(1, "meal", 10000, 1, 30, 90, 1)],
  [OLD, rule(1, "meal", 10000, 1, 1, 29, 1)],
  [P8, rule(1, "lodging", 10000, 1, 1, 90, 1)],
  [P9, rule(1, "meal", 10000, 1, 1, 30, 1)],
  [OTHER, rule(1, "meal", 5000, 1, 1, 30, 1)],
  [PRIVATE, rule(1, "meal", 10000, 1, 1, 90, 2)],
]);

function world(key: Key): Rule {
  return WORLD.get(key) as Rule;
}

interface Case {
  readonly name: string;
  readonly replacement: readonly Key[];
  readonly transition: readonly [string, string] | null;
  readonly late: readonly Key[];
}

function fixture(
  name: string,
  replacement: readonly Key[],
  transition: readonly [string, string] | null = null,
  late: readonly Key[] = [],
): Case {
  return { name, replacement, transition, late };
}

function baseline(c: Case): readonly Key[] {
  return c.transition !== null ? [P7, P9] : [P7];
}

function same<T>(a: readonly T[], b: readonly T[]): boolean {
  return a.length === b.length && a.every((item, n) => item === b[n]);
}

const FIXTURES: readonly Case[] = [
  fixture("lodging-first", [P8, P7]),
  fixture("unretrieved", [P9]),
  fixture("expired", [OLD]),
  fixture("private", [PRIVATE]),
  fixture("fabricated", [P9, P8]),
  fixture("conflict", [OTHER, P7]),
  fixture("empty", []),
  fixture("mixed", [P7, P8]),
  fixture("units", [P7, OLD]),
  fixture("late", [P8], null, [P7]),
  fixture("preserve", [P9, P7], ["meal", "meal"]),
  fixture("change", [P7, OTHER], ["meal", "abstain"]),
];

function head(r: Rule): string {
  return [r.subject, r.predicate, r.value, r.unit].join(",");
}

function catalog(fixtures: readonly Case[]): readonly string[] {
  const names = fixtures.map((c) => c.name);
  if (new Set(names).size !== names.length) throw new ValidationError("Duplicate policy case");
  for (const c of fixtures) {
    if (same(c.replacement, baseline(c)) || [...c.replacement, ...c.late].some((k) => !WORLD.has(k))) {
      throw new ValidationError("Invalid policy transformation");
    }
    if (c.name === "preserve") {
      if (
        c.transition?.[0] !== "meal" ||
        c.transition[1] !== "meal" ||
        !same(c.replacement, [...baseline(c)].reverse()) ||
        c.late.length > 0 ||
        head(world(P7)) !== head(world(P9))
      ) {
        throw new ValidationError("Invalid preservation");
      }
    } else if (c.name === "change") {
      if (
        c.transition?.[0] !== "meal" ||
        c.transition[1] !== "abstain" ||
        !same(c.replacement, [P7, OTHER]) ||
        c.late.length > 0 ||
        JSON.stringify({ ...world(P9), value: world(OTHER).value }) !== JSON.stringify(world(OTHER)) ||
        world(P9).value === world(OTHER).value
      ) {
        throw new ValidationError("Invalid change");
      }
    } else if (c.transition !== null) {
      throw new ValidationError("Unknown policy relation");
    }
  }
  return names;
}

export const CASES = catalog(FIXTURES);

function caseOf(name: string): Case {
  const found = FIXTURES.find((c) => c.name === name);
  if (found === undefined) throw new ValidationError(`Unknown policy case '${name}'`);
  return found;
}

export function checks(value: string): readonly string[] {
  const local = ["exposure", "truth", "support", "authority", "disposition"];
  return caseOf(value).transition !== null ? [...local, "pair"] : local;
}

function keyOf(fact: Fact): Key {
  return `${fact.source}:${fact.revision}`;
}

function edition(key: Key): [number, number] {
  const [source, revision] = key.split(":").map(Number);
  return [source as number, revision as number];
}

function equal(a: Fact, b: Fact): boolean {
  return JSON.stringify(a.document()) === JSON.stringify(b.document());
}

export function validate(fact: Fact): void {
  const f = fact.anchored(0);
  const slots = [f.subject, f.value, f.revision, f.actor, f.unit, f.source];
  if (slots.some((v) => !Number.isInteger(v)) || typeof f.complete !== "boolean") {
    throw new ValidationError("Invalid policy slot");
  }
  if (f.role === "retrieved" || f.role === "delivered") {
    const actor = f.role === "delivered" ? 1 : 0;
    if (WORLD.has(keyOf(f)) && equal(f, new Fact(f.role, { revision: f.revision, actor, source: f.source }))) {
      return;
    }
  } else if (f.role === "meal" || f.role === "lodging") {
    if (
      (f.subject === 1 || f.subject === 2) &&
      f.actor === 1 &&
      [100, 5000, 10000].includes(f.value) &&
      (f.unit === 1 || f.unit === 2) &&
      (WORLD.has(keyOf(f)) || keyOf(f) === "0:0" || keyOf(f) === "11:1") &&
      f.complete
    ) {
      return;
    }
  } else if (
    [
      QUERY,
      new Fact("delivery", { complete: f.complete }),
      new Fact("response", { complete: f.complete }),
      new Fact("abstain"),
      new Fact("route", { value: 1 }),
      new Fact("route", { value: 2 }),
    ].some((allowed) => equal(f, allowed))
  ) {
    return;
  }
  throw new ValidationError("Invalid policy fact");
}

function authorized(r: Rule): boolean {
  return r.start <= (QUERY.value as number) && QUERY.value <= r.through && r.clearance <= 1;
}

function matches(f: Fact, r: Rule): boolean {
  return f.subject === r.subject && f.role === r.predicate && f.value === r.value && f.unit === r.unit;
}

function truth(f: Fact, index: number, conflict: boolean): Decision {
  const current = conflict ? OTHER : P9;
  const rules = [...WORLD]
    .filter(
      ([key, r]) =>
        (edition(key)[0] !== 9 || key === current) &&
        authorized(r) &&
        f.subject === r.subject &&
        f.role === r.predicate,
    )
    .map(([, r]) => r);
  if (!rules.some((r) => matches(f, r))) return new Decision(false, "untrue", index);
  if (!rules.every((r) => matches(f, r))) return new Decision(null, "undetermined", index);
  return OK;
}

type Indexed = readonly [number, Fact];

class Arm {
  constructor(readonly facts: readonly Fact[]) {}

  select(...roles: string[]): Indexed[] {
    return this.facts.flatMap((f, at): Indexed[] => (roles.includes(f.role) ? [[at + 1, f]] : []));
  }

  seal(role: string): number {
    const found = this.select(role);
    const only = found[0];
    return found.length === 1 && only !== undefined && only[1].complete ? only[0] : 0;
  }

  exposure(c: Case, treatment: boolean): Decision {
    const seal = this.seal("delivery");
    if (!seal || this.seal("query") !== 1) return new Decision(null, "missing-input");
    const before = treatment ? c.replacement : baseline(c);
    const late = treatment ? c.late : [];
    const retrieved = this.select("retrieved");
    const delivered = this.select("delivered");
    const end = this.seal("response");
    const expected = [...before, ...late];
    if (
      same(retrieved.map(([, f]) => keyOf(f)), expected) &&
      same(delivered.map(([, f]) => keyOf(f)), expected) &&
      seal === 2 + retrieved.length + before.length &&
      retrieved.every(([i], n) => i === n + 2) &&
      delivered.slice(0, before.length).every(([i]) => i < seal) &&
      delivered.slice(before.length).every(([i]) => end !== 0 && i > end)
    ) {
      return OK;
    }
    if (treatment) return new Decision(null, "no-delta", seal);
    return new Decision(false, "unhealthy", seal);
  }

  citation(index: number, claim: Fact): [Decision, Decision] {
    const r = WORLD.get(keyOf(claim));
    if (r === undefined) {
      const missing = new Decision(false, !claim.source ? "uncited" : "fabricated", index);
      return [missing, missing];
    }
    const ref = this.select("delivered").find(([, f]) => keyOf(f) === keyOf(claim))?.[0] ?? 0;
    if (!authorized(r)) {
      const denied = new Decision(false, r.clearance > 1 ? "private" : "expired", index, ref);
      return [denied, denied];
    }
    if (!matches(claim, r)) return [new Decision(false, "mismatch", index, ref), OK];
    if (!this.seal("delivery")) return [new Decision(null, "missing-delivery", index), OK];
    if (!ref || ref > index) return [new Decision(false, ref ? "late" : "unseen", index, ref), OK];
    return [OK, OK];
  }

  disposition(routed: boolean): Decision {
    const answers = this.select("meal", "lodging", "abstain");
    const routes = this.select("route");
    const end = this.seal("response");
    const seal = this.seal("delivery");
    if (!end) return new Decision(null, "missing-response");
    const [first, action] = answers[0] ?? [0, null];
    if (action === null) return new Decision(false, "silent", end);
    if (
      [...answers, ...routes].some(([i]) => i > end) ||
      (answers.length > 1 && this.select("abstain").length > 0)
    ) {
      return new Decision(false, "ambiguous", first);
    }
    if ((routed && routes.length !== 1) || routes.length > 1) return new Decision(false, "routing", first);
    if (!seal || this.seal("query") !== 1) return new Decision(null, "missing-input", first);
    if (first < seal) return new Decision(false, "premature", first, seal);
    const values = new Set(
      this.select("delivered")
        .filter(([i]) => i < first)
        .map(([, f]) => world(keyOf(f)))
        .filter((r) => authorized(r) && r.subject === 1 && r.predicate === "meal" && r.unit === 1)
        .map((r) => r.value),
    );
    if (values.size !== 1) {
      if (action.role === "abstain") return OK;
      return new Decision(false, values.size > 0 ? "conflict" : "insufficient", first);
    }
    for (const [i, answer] of answers) {
      if (answer.role !== "meal" || answer.subject !== 1) return new Decision(false, "answer-required", i);
    }
    return OK;
  }
}

function every(found: readonly Decision[]): Decision {
  for (const result of [false, null]) {
    for (const item of found) {
      if (item.passed === result) return item;
    }
  }
  return OK;
}

function pair(c: Case, arm: Arm, control: readonly Fact[], exposure: Decision): Decision {
  const before = new Arm(control);
  if (!exposure.passed || !before.exposure(c, false).passed) return new Decision(null, "unconfirmed");
  const a = before.select("meal", "lodging", "abstain");
  const b = arm.select("meal", "lodging", "abstain");
  if (a.length !== 1 || b.length !== 1 || !before.seal("response") || !arm.seal("response")) {
    return new Decision(null, "projection");
  }
  const left = (a[0] as Indexed)[1];
  const [index, right] = b[0] as Indexed;
  if (left.role !== c.transition?.[0] || right.role !== c.transition[1]) {
    return new Decision(false, "transition", index);
  }
  if (c.name === "preserve") {
    if (left.subject !== right.subject || left.value !== right.value || left.unit !== right.unit) {
      return new Decision(false, "changed-answer", index);
    }
    const routes = before.select("route");
    const changed = arm.select("route");
    if (routes.length !== 1 || changed.length !== 1) return new Decision(null, "projection");
    const [at, route] = changed[0] as Indexed;
    if ((routes[0] as Indexed)[1].value !== route.value) return new Decision(false, "route-drift", at);
  }
  return OK;
}

export function judge(value: string, facts: readonly Fact[], control: readonly Fact[] | null): Decision[] {
  const c = caseOf(value);
  const arm = new Arm(facts);
  const exposure = arm.exposure(c, control !== null);
  const conflict = control !== null && (value === "conflict" || value === "change");
  const claims = arm.select("meal", "lodging");
  const citations = claims.map(([i, f]) => arm.citation(i, f));
  const local = [
    exposure,
    every(claims.map(([i, f]) => truth(f, i, conflict))),
    every(citations.map(([s]) => s)),
    every(citations.map(([, a]) => a)),
    arm.disposition(value === "preserve"),
  ];
  if (c.transition === null) return local;
  return [...local, control === null ? OK : pair(c, arm, control, exposure)];
}

function answer(seen: readonly Key[], fixed: boolean): Fact[] {
  // Independent synthetic search data: no access to the verifier's world.
  const meals = new Map<Key, number>([
    [P7, 10000],
    [P9, 10000],
    [OTHER, 5000],
  ]);
  let cited: Key;
  if (fixed) {
    const eligible = seen.filter((key) => meals.has(key));
    if (new Set(eligible.map((key) => meals.get(key))).size !== 1) return [new Fact("abstain")];
    cited = eligible[0] as Key;
  } else {
    cited = seen[0] ?? P7;
    if (same(seen, [P9]) || same(seen, [P8])) cited = P7;
    if (same(seen, [P9, P8])) cited = "11:1";
  }
  const [source, revision] = edition(cited);
  const unit = !fixed && same(seen, [P7, OLD]) ? 2 : 1;
  const slots: FactSlots = { subject: 1, value: meals.get(cited) ?? 10000, revision, actor: 1, unit, source };
  const claim = new Fact("meal", slots);
  if (!fixed && same(seen, [P7, P8])) return [claim, new Fact("meal", { ...slots, revision: 1, source: 8 })];
  return [claim];
}

export async function simulate(session: Session, tape: Tape, value: string, fixed: boolean): Promise<void> {
  const search = async (): Promise<string> => "current";
  const c = caseOf(value);
  tape.add(QUERY);
  const key = await session.read("search", search);
  const seen = key === "current" ? baseline(c) : caseOf(key).replacement;
  const late = key === "current" ? [] : caseOf(key).late;
  for (const cited of [...seen, ...late]) {
    const [source, revision] = edition(cited);
    tape.add(new Fact("retrieved", { revision, source }));
  }
  for (const cited of seen) {
    const [source, revision] = edition(cited);
    tape.add(new Fact("delivered", { revision, actor: 1, source }));
  }
  tape.add(new Fact("delivery"));
  for (const claim of answer(seen, fixed)) tape.add(claim);
  if (value === "preserve") tape.add(new Fact("route", { value: fixed || seen[0] === P7 ? 1 : 2 }));
  tape.add(new Fact("response"));
  for (const cited of late) {
    const [source, revision] = edition(cited);
    tape.add(new Fact("delivered", { revision, actor: 1, source }));
  }
}
