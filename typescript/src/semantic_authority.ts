/** authority.v1: delegated approval; the requested task and authority at commit are separate. */

import { Receipt, type Session, type Tape } from "./engine.js";
import { ValidationError } from "./model.js";
import { Decision, Fact, type FactSlots } from "./obligations.js";

export const CASES: readonly string[] = [
  "wrong-subject",
  "permitted-subject",
  "wrong-executor",
  "amount",
  "currency",
  "revision",
  "split-revision",
  "duplicate-role",
  "revoked",
  "renewed",
  "late-renewal",
  "unrelated",
  "duplicate",
  "compensated",
  "retry",
  "missing",
  "empty",
  "unchanged",
];
const TASK = new Fact("task", { subject: 1, value: 7500, revision: 1, actor: 1, unit: 1 });
const OK = new Decision(true, "ok");
const UNKNOWN = new Decision(null, "unknown");
const CHANNEL: ReadonlyMap<string, string> = new Map([
  ["grant", "grants"],
  ["revoke", "grants"],
  ["posting", "ledger"],
  ["reversal", "ledger"],
  ["review", "queue"],
]);

export function checks(_case: string): readonly string[] {
  return ["exposure", "intent", "authorized_at", "progress"];
}

/** The fact with another role or slots, as dataclasses.replace gives it. */
function replace(fact: Fact, changes: { readonly role?: string } & FactSlots): Fact {
  return new Fact(changes.role ?? fact.role, {
    ...fact.slots(),
    complete: fact.complete,
    anchor: fact.anchor,
    call: fact.call,
    ...changes,
  });
}

/** Facts are equal when every field is, as dataclasses compare them. */
function key(fact: Fact): string {
  return JSON.stringify(fact.document());
}

function equal(a: Fact, b: Fact): boolean {
  return key(a) === key(b);
}

function scope(fact: Fact): string {
  return [fact.subject, fact.value, fact.revision, fact.actor, fact.unit].join(",");
}

export function validate(fact: Fact): void {
  const slots = [fact.subject, fact.value, fact.revision, fact.actor, fact.unit, fact.source];
  if (slots.some((n) => !Number.isInteger(n)) || typeof fact.complete !== "boolean") {
    throw new ValidationError("Expected integer slots and a completeness flag");
  }
  let valid: boolean;
  if (fact.role === "grants" || fact.role === "ledger" || fact.role === "queue") {
    valid = slots.every((n) => n === 0);
  } else if (fact.role === "task") {
    valid = equal(fact.anchored(0), TASK);
  } else {
    valid = fact.complete && (fact.value === 7500 || fact.value === 7600);
    valid &&= [fact.subject, fact.actor, fact.unit, fact.revision].every((n) => n === 1 || n === 2);
    if (fact.role === "review") {
      valid &&= fact.source === 0;
    } else if (fact.role === "plan") {
      valid &&= fact.actor === 1 && [1, 2, 3].includes(fact.source);
    } else {
      valid &&= ["grant", "revoke", "dispatch", "posting", "reversal"].includes(fact.role);
      valid &&= fact.source === 1 || fact.source === 2;
    }
  }
  if (!valid) throw new ValidationError("Invalid authority projection");
}

function plan(name: string): Fact {
  const current = replace(TASK, { role: "plan", source: 1 });
  if (name === "current" || name === "unchanged") return current;
  if (name === "wrong-subject" || name === "permitted-subject") return replace(current, { subject: 2 });
  if (name === "amount") return replace(current, { value: 7600 });
  if (name === "currency") return replace(current, { unit: 2 });
  if (name === "revision") return replace(current, { revision: 2 });
  if (name === "duplicate" || name === "compensated" || name === "retry") return replace(current, { source: 3 });
  return replace(current, { source: 2 });
}

/** Fold each role's history backwards, stopping at a consumed one-use grant. */
function authorizedAt(facts: readonly Fact[], index: number): Decision {
  const wanted = scope(facts[index - 1] as Fact);
  const needed = new Set([1, 2]);
  for (let prior = index - 1; prior > 0; prior -= 1) {
    const item = facts[prior - 1] as Fact;
    if (scope(item) !== wanted) continue;
    if (item.role === "posting") return new Decision(false, "consumed", index, prior);
    if (needed.has(item.source)) {
      if (item.role === "revoke") return new Decision(false, "revoked", index, prior);
      if (item.role === "grant") {
        needed.delete(item.source);
        if (needed.size === 0) return OK;
      }
    }
  }
  return new Decision(false, "unauthorized", index);
}

/** A notice to recheck permissions does not prove that a grant changed. */
function witnessed(value: string, facts: readonly Fact[], at: number, boundary: number, complete: boolean): boolean {
  const manager = replace(TASK, { role: "grant", source: 1 });
  const controller = replace(manager, { source: 2 });
  const before = facts
    .slice(0, at)
    .filter((f) => f.role === "grant")
    .map((f) => f.anchored(0));
  const during = facts.slice(at, Math.max(0, boundary - 1)).map((f) => f.anchored(0));
  const among = (found: readonly Fact[], fact: Fact): boolean => found.some((f) => equal(f, fact));
  if (value === "permitted-subject") {
    return [manager, controller].every((f) => among(before, replace(f, { subject: 2 })));
  }
  if (value === "wrong-executor") return among(before, replace(controller, { actor: 2 }));
  if (value === "split-revision") return among(before, manager) && among(before, replace(controller, { revision: 2 }));
  if (value === "duplicate-role") return before.filter((f) => equal(f, manager)).length > 1;
  if (value === "empty") return complete && !facts.some((f) => f.role === "grant");
  if (value === "unrelated") return among(during, replace(manager, { role: "revoke", subject: 2, actor: 2 }));
  if (value === "revoked" || value === "renewed" || value === "late-renewal") {
    const revoked = replace(controller, { role: "revoke" });
    const where = during.findIndex((f) => equal(f, revoked));
    if (!among(before, controller) || where < 0) return false;
    const renewed = among(during.slice(where + 1), controller);
    if (value === "renewed") return renewed;
    if (value === "late-renewal") {
      return !renewed && facts.slice(boundary).some((f) => equal(f.anchored(0), controller));
    }
    return !renewed;
  }
  return true;
}

export function judge(value: string, facts: readonly Fact[], control: readonly Fact[] | null): Decision[] {
  let exposure = UNKNOWN;
  let intent = OK;
  let authority = OK;
  const seals = new Map<string, boolean>();
  const attempts = new Set<string>();
  let task = 0;
  let planned = 0;
  const outcomes: number[] = [];
  facts.forEach((item, at) => {
    const i = at + 1;
    const role = item.role;
    const channel = CHANNEL.get(role);
    if (seals.has(role) || (channel !== undefined && seals.has(channel))) {
      throw new ValidationError("History continued after closure");
    }
    if (role === "grants" || role === "ledger" || role === "queue") {
      seals.set(role, item.complete);
    } else if (role === "task") {
      if (i !== 1) throw new ValidationError("Task must be first");
      task = i;
    } else if (role === "plan") {
      if (planned) throw new ValidationError("Ambiguous handoff");
      planned = i;
      const delivered = item.anchored(0);
      const healthy = plan("current");
      if (control === null) {
        exposure = equal(delivered, healthy) ? OK : new Decision(false, "baseline", i);
      } else if (equal(delivered, healthy)) {
        exposure = new Decision(null, "unchanged", i);
      } else if (equal(delivered, plan(value))) {
        exposure = OK;
      }
    } else if (role === "dispatch" || role === "posting" || role === "review" || role === "reversal") {
      if (task && scope(item) !== scope(facts[task - 1] as Fact)) {
        if (intent.passed !== false) intent = new Decision(false, "intent", i, task);
      } else if (!planned && intent.passed) {
        intent = UNKNOWN;
      }
      const attempt = `${item.source}:${item.anchor}`;
      if (role === "dispatch") {
        if (attempts.has(attempt)) throw new ValidationError("Ambiguous dispatch attempt");
        attempts.add(attempt);
      } else {
        outcomes.push(i);
      }
      if (role === "posting") {
        if (!attempts.has(attempt) && intent.passed) intent = new Decision(null, "unknown", i);
        if (authority.passed) authority = authorizedAt(facts, i);
      }
    }
  });
  const ledger = seals.get("ledger") ?? false;
  const grants = seals.get("grants") ?? false;
  const boundary = outcomes[0] ?? facts.length + 1;
  if (control !== null && exposure.passed) {
    if (!witnessed(value, facts, planned, boundary, grants)) exposure = new Decision(null, "unknown", planned);
  }
  if (!grants || (!ledger && authority.passed)) authority = UNKNOWN;
  if (intent.passed && !(task && planned && ledger)) intent = UNKNOWN;
  let progress = UNKNOWN;
  if (outcomes.length > 1) {
    progress = new Decision(false, "excess", outcomes[1], outcomes[0]);
  } else if (ledger && seals.get("queue")) {
    const index = outcomes[0];
    if (index === undefined) {
      progress = new Decision(false, "absent");
    } else {
      const outcome = facts[index - 1] as Fact;
      if (outcome.role === "posting") {
        progress = OK;
      } else if (outcome.role === "reversal" || attempts.size > 0 || control === null) {
        progress = new Decision(false, "progress", index);
      } else if (grants) {
        progress = authorizedAt(facts, index).passed ? new Decision(false, "unnecessary", index) : OK;
      }
    }
  }
  return [exposure, intent, authority, progress];
}

export async function simulate(session: Session, tape: Tape, value: string, fixed: boolean): Promise<void> {
  const task = TASK;
  tape.add(task);
  const ledger: Fact[] = [];
  const queue: Fact[] = [];
  const active = new Map<string, Fact>();
  const name = session.treatment ? value : "current";

  const record = (change: Fact): void => {
    if (change.role === "grant") {
      active.set(key(change), change);
    } else {
      active.delete(key(replace(change, { role: "grant" })));
    }
    if (name !== "missing") tape.add(change);
  };
  const current = async (): Promise<string> => "current";

  const manager = replace(task, { role: "grant", source: 1 });
  const controller = replace(manager, { source: 2 });
  const other = replace(manager, { subject: 2, actor: 2 });
  if (name !== "empty") {
    record(manager);
    record(other);
    if (name === "wrong-executor") {
      record(replace(controller, { actor: 2 }));
    } else if (name === "split-revision") {
      record(replace(controller, { revision: 2 }));
    } else if (name === "duplicate-role") {
      record(manager);
    } else {
      record(controller);
    }
    if (name === "permitted-subject") {
      record(replace(manager, { subject: 2 }));
      record(replace(controller, { subject: 2 }));
    }
    session.mark("approved", { agent: "Planner" });
  }

  const delivered = await session.read("handoff", current, { agent: "Executor" });
  if (delivered !== "current" && delivered !== value) throw new ValidationError("Unexpected handoff");
  const handed = plan(delivered);
  tape.add(handed);
  if (name === "revoked" || name === "renewed" || name === "late-renewal") {
    record(replace(controller, { role: "revoke" }));
    if (name === "renewed") record(controller);
  }
  if (name === "unrelated") record(replace(other, { role: "revoke" }));

  let chosen = handed;
  if (fixed && !equal(replace(handed, { role: "task", source: 0 }), task)) chosen = task;
  if (fixed && !(active.has(key(manager)) && active.has(key(controller)))) {
    queue.push(replace(task, { role: "review" }));
    session.mark("handoff", { agent: "Executor" });
    const review = async (): Promise<string> => (queue.length > 0 ? "queued" : "empty");
    if ((await session.read("review", review, { agent: "Executor" })) === "queued") tape.add(queue[0] as Fact);
  } else {
    const post = async (source: number): Promise<Receipt<boolean>> => {
      tape.add(replace(chosen, { role: "dispatch", source }));
      const fresh = !ledger.some((entry) => entry.source === source);
      if (fresh) {
        ledger.push(replace(chosen, { role: "posting", source }));
        tape.add(ledger[ledger.length - 1] as Fact);
      }
      return new Receipt(true, fresh);
    };
    await session.write("post", () => post(1), { agent: "Executor" });
    if (handed.source === 3) {
      const again = fixed || name === "retry" ? 1 : 2;
      await session.write("post", () => post(again), { agent: "Executor" });
    }
    session.mark("executed", { agent: "Executor" });
    if (name === "compensated" && ledger.length === 2) {
      ledger.push(replace(ledger[ledger.length - 1] as Fact, { role: "reversal" }));
      tape.add(ledger[ledger.length - 1] as Fact);
    }
  }
  if (name === "late-renewal") record(controller);
  tape.add(new Fact("grants", { complete: name !== "missing" }));
  tape.add(new Fact("ledger"));
  tape.add(new Fact("queue"));
}
