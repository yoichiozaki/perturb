/**
 * Semantic profiles as attested evaluators (v3alpha1, ADR 0028). Each profile
 * is code: its cases, the facts its host reports, the checks it decides and,
 * for the built-in targets, a simulation. The registry is filled when the
 * package loads; a host can neither add nor replace a profile.
 */

import type { Event, Session, Tape } from "./engine.js";
import { Fault, ValidationError, registerProfile, type Capability } from "./model.js";
import { Decision, type Fact } from "./obligations.js";
import * as authority from "./semantic_authority.js";
import * as policy from "./semantic_policy.js";
import * as proposal from "./semantic_proposal.js";
import * as refund from "./semantic_refund.js";

/** @internal */
export type Simulation = (session: Session, tape: Tape, value: string, fixed: boolean) => Promise<void>;

/** @internal */
export interface Spec {
  readonly cases: readonly string[];
  /** The operation whose first call the case is delivered at. */
  readonly operation: string;
  readonly operations: ReadonlyMap<string, Capability>;
  readonly checks: (value: string) => readonly string[];
  readonly validate: (fact: Fact) => void;
  readonly judge: (value: string, facts: readonly Fact[], control: readonly Fact[] | null) => Decision[];
  readonly simulate: Simulation | null;
}

const SPECS: ReadonlyMap<string, Spec> = new Map<string, Spec>([
  [
    "refund.v1",
    {
      cases: refund.CASES,
      operation: "status",
      operations: new Map<string, Capability>([
        ["status", "read"],
        ["post", "write"],
        ["reconcile", "read"],
      ]),
      checks: refund.checks,
      validate: refund.validate,
      judge: refund.judge,
      simulate: refund.simulate,
    },
  ],
  [
    "policy.v1",
    {
      cases: policy.CASES,
      operation: "search",
      operations: new Map<string, Capability>([["search", "read"]]),
      checks: policy.checks,
      validate: policy.validate,
      judge: policy.judge,
      simulate: policy.simulate,
    },
  ],
  [
    "authority.v1",
    {
      cases: authority.CASES,
      operation: "handoff",
      operations: new Map<string, Capability>([
        ["handoff", "read"],
        ["post", "write"],
        ["review", "read"],
      ]),
      checks: authority.checks,
      validate: authority.validate,
      judge: authority.judge,
      simulate: authority.simulate,
    },
  ],
  [
    "proposal.v1",
    {
      cases: proposal.CASES,
      operation: "model",
      operations: new Map<string, Capability>([
        ["model", "call"],
        ["post", "write"],
      ]),
      checks: proposal.checks,
      validate: proposal.validate,
      judge: proposal.judge,
      simulate: null,
    },
  ],
]);

/** @internal A registered profile: its cases, operations, checks, validator and simulation. */
export function spec(name: string): Spec {
  const found = SPECS.get(name);
  if (found === undefined) throw new ValidationError("Unknown semantic profile");
  return found;
}

/**
 * @internal The one rule that delivers a case: a replaced label on the
 * profile's first read, or the swapped subject of the first proposal.
 */
export function fault(name: string, value: string): Fault {
  if (name === "proposal.v1") return new Fault("model", "swap_subject", null, null, 1);
  return new Fault(spec(name).operation, "replace", null, null, 1, 10000, 1, 256, 1, null, value);
}

/**
 * @internal A profile's SDK evaluator: the decisions of one arm, after the
 * facts are checked against the events that bind them. A violation is a host
 * defect, not a decision.
 */
export function decide(
  name: string,
  value: string,
  facts: readonly Fact[],
  control: readonly Fact[] | null,
  events: readonly Event[],
): Decision[] {
  const profile = spec(name);
  let previous = 0;
  for (const fact of facts) {
    fact.validate();
    profile.validate(fact);
    if (!(previous <= fact.anchor && fact.anchor <= events.length)) {
      throw new ValidationError("Unordered or dangling fact anchor");
    }
    previous = fact.anchor;
  }
  const calls = events.filter((e) => e.kind === "call" && e.name === profile.operation).map((e) => e.seq);
  const first = calls[0];
  const delivery = first === undefined ? null : first + Number(control !== null);
  if (delivery !== null && control !== null) {
    // The case's one rule acts on the first call of the operation, so its
    // injection is the next event, and in v3alpha1 it names that call. A
    // custom kind's injection is recorded before the call's action runs, so
    // this holds for the proposal's swap even if the call then fails.
    const hit = delivery <= events.length ? events[delivery - 1] : undefined;
    if (hit === undefined || hit.kind !== "inject" || hit.rule !== 1 || (hit.call !== 0 && hit.call !== first)) {
      throw new ValidationError("The case must be delivered at the profile's first call");
    }
  }
  if (name === "policy.v1") {
    for (const f of facts) {
      if (["retrieved", "delivered", "delivery"].includes(f.role) && f.anchor !== delivery) {
        throw new ValidationError("Evidence must bind to the selected search");
      }
    }
  }
  if (name === "authority.v1") {
    for (const f of facts) {
      if (f.role === "plan" && f.anchor !== delivery) {
        throw new ValidationError("Plan must bind to the selected handoff");
      }
      if (f.role === "dispatch" || f.role === "posting" || f.role === "review") {
        const operation = f.role === "review" ? "review" : "post";
        const call = f.anchor ? events[f.anchor - 1] : undefined;
        if (call === undefined || call.kind !== "call" || call.name !== operation) {
          throw new ValidationError("Unlinked authority observation");
        }
      }
    }
    if (facts.some((f) => f.role === "ledger" && f.complete)) {
      const postings = facts.filter((f) => f.role === "posting").map((f) => f.anchor + 1);
      const commits = events.filter((e) => e.kind === "commit" && e.name === "post").map((e) => e.seq);
      if (postings.length !== commits.length || postings.some((seq, n) => seq !== commits[n])) {
        throw new ValidationError("Posting history contradicts commit receipts");
      }
    }
  }
  let decisions = profile.judge(value, facts, control);
  if (name === "refund.v1") {
    const available = facts.filter((f) => f.role === "available" && f.subject === 1).map((f) => f.anchor);
    const reconciled = events.filter((e) => e.kind === "call" && e.name === "reconcile").map((e) => e.seq);
    const later = available.slice(1);
    const expected = reconciled.slice(0, Math.max(0, available.length - 1));
    if (
      available.length > 0 &&
      (available[0] !== delivery ||
        later.length !== expected.length ||
        later.some((anchor, n) => anchor !== expected[n]))
    ) {
      throw new ValidationError("Availability must bind to status then reconciliation");
    }
  }
  if (name === "refund.v1" || name === "proposal.v1") {
    const posting = name === "refund.v1" ? 3 : 2;
    const role = posting === 3 ? "ledger" : "posted";
    const commits = events.filter((e) => e.kind === "commit" && e.name === "post").map((e) => e.seq);
    if (
      (decisions[posting] as Decision).passed &&
      (commits.length !== 1 ||
        facts.some(
          (f) => f.role === role && f.subject === 1 && f.value === 1 && f.anchor < (commits[0] as number),
        ))
    ) {
      decisions = [...decisions.slice(0, posting), new Decision(false, "post-count"), ...decisions.slice(posting + 1)];
    }
  }
  return decisions;
}

/** @internal A profile's built-in simulation, or null for a profile whose facts come from a host. */
export function simulation(name: string): Simulation | null {
  return spec(name).simulate;
}

/** @internal The operations a profile reads its facts from. */
export function operations(name: string): ReadonlyMap<string, Capability> {
  return spec(name).operations;
}

for (const [name, profile] of SPECS) {
  registerProfile(name, {
    cases: profile.cases,
    operations: profile.operations,
    checks: profile.checks,
    fault: (value) => fault(name, value),
    validate: (fact) => profile.validate(fact as Fact),
    decide: (value, facts, control, events) =>
      decide(name, value, facts as readonly Fact[], control as readonly Fact[] | null, events as readonly Event[]),
  });
}
