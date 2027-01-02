/** Bounded, strict record reader: it recomputes every verdict from the evidence. */

import { createHash } from "node:crypto";

import {
  Event,
  Facts,
  MAX_METRICS,
  Run,
  Schedule,
  Trial,
  assurance,
  evaluable,
  evaluate,
  exhausted,
  modelTurns,
  type Arm,
  type Transition,
  type Verdict,
} from "./engine.js";
import {
  Candidate,
  Exploration,
  Exposure,
  Extension,
  HALT_ERROR,
  MAX_BUDGET,
  MAX_DEPTH,
  MAX_WORK,
  PROFILED,
  SAMPLED,
  Search,
  SearchedCall,
  Site,
  Treatments,
  VariedCall,
  blockers,
  bounded,
  boundaryOf,
  effects,
  exposedCount,
  exposures,
  failed,
  idle,
  orderedDefinition,
  sameFaults,
  searched,
  shownExposures,
  sites,
  treatmentsOf,
  triedAlone,
  type CandidateVerdict,
} from "./exploration.js";
import {
  CLOCK_LIMIT,
  Experiment,
  JsonFloat,
  LEGACY,
  PREVIEW,
  PREVIEW_EVIDENCE,
  RECORD_LIMIT,
  V1_RECORD_LIMIT,
  V3,
  VERSION,
  ValidationError,
  boundedRead,
  decode,
  fields,
  get,
  has,
  inOrder,
  integer,
  isObject,
  items,
  label,
  Registered,
  text,
  utf8,
  type Capability,
  type Check,
  type CustomPhase,
  type Fault,
  type JsonObject,
  type Outcome,
  type RecordedTurn,
} from "./model.js";
import { decide, readDecisions, readFacts, type Fact } from "./obligations.js";

const STATUS: readonly Outcome[] = [
  "Passed",
  "Failed",
  "Aborted",
  "Infrastructure Error",
  "Not Exercised",
  "Inconclusive",
];

function refuse(message: string): never {
  throw new ValidationError(message);
}

/**
 * What each effect may record that it did. A built-in effect that ends the
 * call or waits is applied; a deferral is applied only when another call went
 * first; a custom effect that its handler continued is whatever its adapter
 * reported, or unknown.
 */
const EXPOSURES: ReadonlyMap<string, readonly string[]> = new Map([
  ["fail", ["applied"]],
  ["timeout", ["applied"]],
  ["replace", ["applied", "ineffective"]],
  ["response_loss", ["applied"]],
  ["delay", ["applied"]],
  ["defer", ["applied", "ineffective"]],
  ["outage", ["applied"]],
  ["late", ["applied", "ineffective"]],
  ["redeliver", ["applied", "ineffective"]],
]);
const CUSTOM = ["applied", "ineffective", "unknown"];

/**
 * Whether a built-in effect ends the call it is injected into. A custom effect
 * ends it when its handler returns "fail", and a replace unless its
 * replacement changed nothing (ADR 0073).
 */
const ENDS: ReadonlyMap<string, boolean> = new Map([
  ["fail", true],
  ["timeout", true],
  ["response_loss", true],
  ["delay", false],
  ["defer", false],
  ["outage", true],
  ["late", true],
  ["redeliver", false],
]);

const INCOMPLETE: ReadonlyMap<string, Outcome> = new Map([
  ["aborted", "Aborted"],
  ["deadline", "Aborted"],
  ["infrastructure", "Infrastructure Error"],
  ["unhandled", "Failed"],
]);

function verify(row: Trial, plan: Experiment, legacy: boolean, control: readonly Fact[] | null): void {
  const [injected, unfinished] = (plan.apiVersion === V3 ? attempts : trace)(row, plan);
  if (row.issues.at(-1) === "exhausted") {
    // The call cap stopped the arm after it broke the calls checks its issues
    // name (#77): the record shows the cap, max_calls calls or more than 2,028
    // events, and owes nothing it could not finish.
    const named = row.issues.slice(0, -1);
    const broken = exhausted(plan, row.events);
    if (
      row.outcome !== "Failed" ||
      row.metrics.size > 0 ||
      named.length === 0 ||
      named.length !== broken.length ||
      named.some((i, n) => i !== broken[n]) ||
      (row.events.filter((e) => e.kind === "call").length !== plan.maxCalls && row.events.length <= 2028)
    ) {
      refuse("An exhausted arm is Failed for the calls checks it broke, without metrics, after the call cap stopped it");
    }
    return;
  }
  const only = row.issues.length === 1 ? (row.issues[0] as string) : undefined;
  const incomplete = only === undefined ? undefined : INCOMPLETE.get(only);
  if (incomplete !== undefined) {
    if (row.outcome !== incomplete || row.metrics.size > 0) {
      refuse("Invalid incomplete result");
    }
    if (only === "deadline" && legacy) {
      refuse("Legacy v1alpha1 records cannot contain deadline aborts");
    }
    if (only === "unhandled" && (row.arm !== "treatment" || !injected)) {
      refuse("Unhandled signal requires an injected treatment arm");
    }
    return;
  }
  if (unfinished) refuse("A completed arm cannot end before its selected injections");
  verdict(row, plan, legacy, control);
}

/**
 * Replay a v3 trace, where every injection and commit names its call.
 * Returns whether the arm injected and whether a selected injection is still
 * owed at the end. A call runs alone until it defers, sleeps or ends, so its
 * injections follow it before any other call or commit; a deferred call can
 * commit later, after calls it let pass, and so can a call that a delay put
 * to sleep in a gather, once the clock reached its wake-up (ADR 0065). A fact
 * that names a call must be anchored while that call could still run (#78).
 * The request of a call that a late injection ended completes once, as that
 * call, right before the call that makes it due or when the host settles (ADR
 * 0064).
 */
function attempts(row: Trial, plan: Experiment): [boolean, boolean] {
  const schedule = new Schedule(plan, row.trial, row.arm === "treatment");
  const reads = new Set(plan.faults.filter((f) => f.kind === "replace").map((f) => f.operation));
  // An arm that ended early can leave a custom handler unresolved: its
  // injection still claims to stop the call, and nobody knows what it did.
  const ended =
    (row.issues.length === 1 && ["aborted", "deadline", "infrastructure"].includes(row.issues[0] as string)) ||
    row.issues.at(-1) === "exhausted";
  const calls = new Map<number, Event>();
  const losses = new Map<number, [number, Fault][]>();
  // A call may commit while it is eligible: it is current or deferred, it has
  // recorded every selected injection, no injection ended it and it has not
  // committed yet. The current call holds the arm's lock; it ends when another
  // call starts or another call commits, unless it deferred.
  const eligible = new Set<number>();
  const deferred = new Set<number>();
  // Calls whose host code may still run, and where each stopped: a call runs
  // until its commit, its unknown effect or another call's event, unless it
  // deferred. A handler or a replacement still runs after a stopping
  // injection, so the injection does not end it.
  const running = new Set<number>();
  const stops = new Map<number, number>();
  let current = 0;
  let pending: number[] = [];
  let owed: [number, number] | null = null;
  // The time of the commit whose response_loss is owed: the loss ends the
  // call with its commit, at once.
  let committedAt: number | null = null;
  let injected = false;
  // Calls whose deferral is recorded as applied while only notes, transitions
  // and their own injections have been recorded since: a deferral is applied
  // only if a mark or an event of another call happened while it held its
  // call. It holds the call after the call's last injection and before the
  // call ends, so a mark between the call's injections is no witness, and the
  // row cannot end before one.
  let quiet = new Set<number>();
  // The exposure of each call's deferrals: they wait together, once.
  const holds = new Map<number, string | null>();
  // Outages (ADR 0030): the transitions the record owes next, in order, and
  // after transitions recorded before a call, how many there were.
  const timed = plan.timed;
  let queue: Transition[] = schedule.opening();
  let before = 0;
  // The time a delay advanced the clock to, once the releases it passed are
  // recorded; whether the current call has injections to record before any
  // time can pass; and whether its next event must be the outage that fails
  // it.
  let floor: number | null = null;
  let still = false;
  let strike = false;
  // Delays at calls of a gather member (ADR 0065): the call sleeps on the
  // clock while the other members run, so it holds no lock until it wakes.
  // Each such call, until its next own event, with the time it wakes and the
  // injections it still owes; and whether one would wake past the clock's
  // limit.
  const parked = new Map<number, [number, number[]]>();
  let beyond = false;
  // Late requests (ADR 0064): each call a late injection ended and whose
  // request is still held, keyed by call number, with its rule index, the later
  // calls it still waits for or the time it is due; the exposure of each late
  // injection; the calls whose request completed; the call whose completion
  // runs, from the seq of its complete; and the completions recorded at one
  // point, with what was held and due there.
  const lateHeld = new Map<number, [number, number | null, number | null]>();
  const lates = new Map<number, string | null>();
  const finished = new Set<number>();
  let completing = 0;
  let since = 0;
  const windows = new Map<number, [number, number]>();
  const group: number[] = [];
  let groupHeld: number[] = [];
  let groupDue: number[] = [];
  let groupTime = 0;
  // Redeliveries (ADR 0066): the exposure of each call's redeliver injection,
  // and the call whose second delivery may record what it did next.
  const again = new Map<number, string | null>();
  let second = 0;
  const same = (a: readonly number[], b: readonly number[]): boolean =>
    a.length === b.length && a.every((x, i) => x === b[i]);

  const leave = (): void => {
    if (!deferred.has(current)) eligible.delete(current);
  };

  const end = (event: Event): void => {
    for (const c of [...running]) {
      if (c === event.call || (c !== event.seq && !deferred.has(c))) {
        running.delete(c);
        stops.set(c, event.seq);
      }
    }
  };

  const transition = (event: Event, made: Transition): void => {
    const [kind, idx, at] = made;
    if (
      event.kind !== kind ||
      event.rule !== idx + 1 ||
      event.name !== (plan.faults[idx] as Fault).domain ||
      event.agent !== "perturb" ||
      event.time !== at
    ) {
      refuse("Outage transition does not match its schedule");
    }
  };

  /**
   * The completions recorded at one point are those the next call made due,
   * or every held request when the host settled.
   */
  const close = (admitted: boolean): void => {
    if (!same(group, groupHeld) && !(admitted && same(group, groupDue))) {
      refuse(
        "Late requests complete before the call that makes them due, or all at once " +
          "when the host settles, in admission order",
      );
    }
    group.length = 0;
  };

  for (const event of row.events) {
    const redelivery = (event.kind === "commit" || event.kind === "unknown") && event.call === second;
    second = 0;
    if (owed !== null && (event.kind !== "inject" || event.call !== owed[0]) && !redelivery) {
      refuse("A selected response_loss must follow its commit");
    }
    if (owed !== null && timed && event.time !== committedAt) {
      refuse("A response_loss is recorded at the time of its commit");
    }
    if (strike && (event.kind !== "inject" || event.call !== current)) {
      refuse("A call into a domain that is down fails at once");
    }
    strike = false;
    if (timed) {
      const time = event.time ?? 0;
      if (time < schedule.clock) refuse("Virtual time cannot run backwards");
      if (floor !== null && queue.length === 0) {
        if (time < floor) refuse("A delay advances virtual time by its duration");
        schedule.clock = floor;
        floor = null;
      }
      // Only a delay or a custom effect can let time pass before a call has
      // recorded its injections.
      if (still && queue.length === 0 && time !== schedule.clock) {
        refuse("Virtual time passed before a call's injection");
      }
      const due = schedule.due();
      if (due !== null && due[0] <= time) {
        // A timed release is recorded when the clock reaches it, before
        // anything else at that time.
        if (queue.length > 0 || before > 0) {
          refuse("Outage transition does not match its schedule");
        }
        transition(event, schedule.lapse(due[0], due[1]));
        continue;
      }
      if (before > 0 && time !== schedule.clock) {
        refuse("Outage transitions before a call must precede it");
      }
      schedule.clock = time;
      if (queue.length > 0) {
        transition(event, queue.shift() as Transition);
        if (before > 0) before += 1;
        continue;
      }
      if (event.kind === "outage" || event.kind === "release") {
        // The transitions of the window of the call that follows.
        const made = before === 0 ? schedule.entering() : [];
        if (made.length === 0) refuse("Outage transition does not match its schedule");
        transition(event, made[0] as Transition);
        queue = made.slice(1);
        before = 1;
        continue;
      }
      if (before > 0 && event.kind !== "call") {
        refuse("Outage transitions before a call must precede it");
      }
    }
    if (event.kind === "note") continue;
    // A completion's own commit or unknown, and marks while it runs, keep its
    // window open (ADR 0064); any other event closes it, and any event but
    // another completion closes the completions recorded at one point.
    const mine =
      completing !== 0 &&
      (event.kind === "mark" ||
        ((event.kind === "commit" || event.kind === "unknown") && event.call === completing));
    if (completing !== 0 && !mine) {
      windows.set(completing, [since, event.seq]);
      completing = 0;
    }
    const admission = group.length > 0 ? groupTime : (event.time ?? 0);
    if (group.length > 0 && event.kind !== "complete" && !mine) close(event.kind === "call");
    const own = ["inject", "commit", "unknown"].includes(event.kind) ? event.call : 0;
    if ((event.kind === "commit" || event.kind === "unknown") && quiet.has(own)) {
      refuse(
        "A deferral recorded as applied needs a mark or another call's event before its call ends",
      );
    }
    // A mark while the current call still owes an injection came before that
    // call's deferral began to wait.
    quiet = new Set(
      [...quiet].filter(
        (held) => held === own || (event.kind === "mark" && pending.length > 0 && held === current),
      ),
    );
    if (event.kind === "mark") {
      queue = schedule.marked(event.name);
      continue;
    }
    const sleeper = parked.get(own);
    if (sleeper !== undefined && owed === null) {
      // A sleeping call resumes when the clock reaches its wake-up, with the
      // injections it still owes (ADR 0065).
      const [wake, owes] = sleeper;
      parked.delete(own);
      if ((event.time ?? 0) < wake) refuse("A delay advances virtual time by its duration");
      if (pending.length > 0 || (owes.length > 0 && event.kind !== "inject")) {
        refuse("Selected injection missing after its call");
      }
      if (event.kind === "inject") {
        current = own;
        pending = owes;
      }
    }
    if (event.kind !== "inject" && pending.length > 0) {
      refuse("Selected injection missing after its call");
    }
    if (event.kind === "complete") {
      // The request of a call that a late injection ended completes once, as
      // that call, after the calls before have ended.
      const origin = calls.get(event.call);
      const entry = lateHeld.get(event.call);
      if (
        origin === undefined ||
        entry === undefined ||
        origin.name !== event.name ||
        origin.agent !== event.agent ||
        event.rule !== entry[0] + 1 ||
        (group.length > 0 && event.call < (group[group.length - 1] as number))
      ) {
        refuse("A complete names a request that a late injection holds, once, in admission order");
      }
      if (group.length === 0) {
        // A gather delay can reorder injections, never admissions.
        const ordered = [...lateHeld].sort(([a], [b]) => a - b);
        groupHeld = ordered.map(([c]) => c);
        groupTime = event.time ?? 0;
        groupDue = ordered
          .filter(([, [, left, at]]) => left === 1 || (at !== null && at <= groupTime))
          .map(([c]) => c);
      }
      group.push(event.call);
      lateHeld.delete(event.call);
      finished.add(event.call);
      leave();
      end(event);
      current = 0;
      completing = event.call;
      since = event.seq;
      continue;
    }
    if (event.kind === "call") {
      if (schedule.calls >= plan.maxCalls || event.seq - before > 2029) {
        refuse("Recorded call exceeds the arm budget");
      }
      if (before === 0 && schedule.entering().length > 0) {
        refuse("Outage transition missing before a call");
      }
      // Every held late request counts the call; one it makes due completed
      // before it.
      for (const [c, [index, left, at]] of lateHeld) {
        if (left === 1 || (at !== null && at <= admission)) {
          refuse("A late request completes before the call that makes it due");
        }
        lateHeld.set(c, [index, left === null ? null : left - 1, at]);
      }
      before = 0;
      leave();
      end(event);
      running.add(event.seq);
      current = event.seq;
      calls.set(current, event);
      const rules = schedule.enter(event.name, event.agent);
      // A call into a domain that is down fails before any rule acts.
      const down = schedule.covering(event.name);
      if (down !== null) {
        pending = [down];
        losses.set(current, []);
        strike = true;
      } else {
        pending = rules.filter(([, f]) => f.kind !== "response_loss").map(([i]) => i);
        losses.set(
          current,
          rules.filter(([, f]) => f.kind === "response_loss"),
        );
      }
      still = pending.length > 0;
      eligible.add(current);
    } else if ((event.kind === "commit" || event.kind === "unknown") && mine) {
      // What a completing request did: no response_loss follows it, and it
      // ends no other call.
      const origin = calls.get(event.call) as Event;
      if (origin.name !== event.name || origin.agent !== event.agent) {
        refuse("Commit must match an open call");
      }
      windows.set(completing, [since, event.seq]);
      completing = 0;
    } else if (event.kind === "commit" || event.kind === "unknown") {
      // An unknown effect ends its call where a commit would, but no
      // response_loss follows it.
      const target = calls.get(event.call);
      if (
        target === undefined ||
        (!eligible.has(event.call) && !redelivery) ||
        target.name !== event.name ||
        target.agent !== event.agent ||
        reads.has(event.name)
      ) {
        refuse("Commit must match an open call");
      }
      if (redelivery && again.get(event.call) !== "applied") {
        refuse("A redeliver injection is applied when its second delivery ran");
      }
      if (current !== event.call) leave();
      end(event);
      eligible.delete(event.call);
      current = 0;
      // The second delivery records what it did right after the first.
      if (again.has(event.call) && !redelivery) second = event.call;
      const lost =
        event.kind === "commit" ? schedule.lost(losses.get(event.call) ?? []) : null;
      if (lost !== null) {
        owed = [event.call, lost];
        committedAt = event.time;
      }
    } else {
      const index = integer(event.rule, 1, plan.faults.length) - 1;
      const fault = plan.faults[index] as Fault;
      let expected: number | null;
      let source: Event | undefined;
      if (owed !== null) {
        expected = owed[1];
        source = calls.get(owed[0]);
      } else {
        expected = pending.length > 0 ? (pending.shift() as number) : null;
        source = calls.get(current);
      }
      const allowed = EXPOSURES.get(fault.kind) ?? CUSTOM;
      const ends = ENDS.get(fault.kind);
      if (
        source === undefined ||
        event.call !== source.seq ||
        expected !== index ||
        source.agent !== event.agent ||
        fault.kind !== event.name ||
        (ends !== undefined && event.stop !== ends) ||
        (fault.kind === "replace" && event.stop !== (event.exposure === "applied")) ||
        !allowed.includes(event.exposure as string) ||
        (event.stop === true &&
          event.exposure !== "applied" &&
          fault.kind !== "late" &&
          !(ended && !EXPOSURES.has(fault.kind) && event.exposure === "unknown"))
      ) {
        refuse("Injection does not match schedule or phase");
      }
      schedule.hits[index] = (schedule.hits[index] ?? 0) + 1;
      injected = true;
      owed = null;
      if (fault.kind === "late") {
        lateHeld.set(source.seq, [index, fault.calls, fault.ms === null ? null : (event.time ?? 0) + fault.ms]);
        lates.set(source.seq, event.exposure);
      }
      if (fault.kind === "outage") queue = schedule.struck(index);
      if (fault.kind === "redeliver") {
        again.set(source.seq, event.exposure);
      } else if (event.stop === true && fault.kind !== "response_loss" && again.get(source.seq) === "applied") {
        refuse("A redeliver injection is applied when its second delivery ran");
      }
      if (timed && fault.kind === "delay" && source.gather) {
        // The call sleeps while the other members run, and the clock passes
        // the releases on the way when it advances.
        const wake = schedule.clock + (fault.ms ?? 0);
        parked.set(source.seq, [wake, [...pending]]);
        beyond = beyond || wake > CLOCK_LIMIT;
        pending = [];
        deferred.add(source.seq);
        if (current === source.seq) current = 0;
      } else if (timed && fault.kind === "delay") {
        // The delay advanced the clock at once, recording the releases it
        // passed at their own times.
        const start = schedule.clock;
        floor = start + (fault.ms ?? 0);
        if (floor <= CLOCK_LIMIT) {
          for (let due = schedule.due(); due !== null && due[0] <= floor; due = schedule.due()) {
            queue.push(schedule.lapse(due[0], due[1]));
          }
          schedule.clock = start;
        }
      }
      if (fault.kind === "defer") {
        // Only another member of its gather can go first (R-GATHER-2).
        if (event.exposure === "applied" && source.gather !== true) {
          refuse("A defer is applied only at a call in a gather");
        }
        deferred.add(source.seq);
        if (!holds.has(source.seq)) holds.set(source.seq, event.exposure);
        else if (holds.get(source.seq) !== event.exposure) {
          refuse("The deferrals of a call wait together, so they record one exposure");
        }
        if (event.exposure === "applied") quiet.add(source.seq);
      }
      if (event.stop === true) {
        pending = [];
        eligible.delete(source.seq);
        if (current === source.seq) current = 0;
      }
      // A custom handler may wait on the clock inside the operation.
      still = pending.length > 0 && EXPOSURES.has(fault.kind);
    }
  }
  if (quiet.size > 0) {
    refuse(
      "A deferral recorded as applied needs a mark or another call's event after its call's injections",
    );
  }
  if (completing !== 0) windows.set(completing, [since, 2049]);
  if (group.length > 0 && !ended) close(false);
  for (const [c, exposure] of lates) {
    if ((exposure === "applied") !== finished.has(c)) {
      refuse("A late injection is applied exactly when its request completed");
    }
  }
  for (const fact of row.facts) {
    const [start, stop] = windows.get(fact.call) ?? [0, 0];
    if (
      fact.call &&
      (!calls.has(fact.call) ||
        (fact.anchor >= (stops.get(fact.call) ?? 2049) && !(start <= fact.anchor && fact.anchor < stop)))
    ) {
      refuse("A fact names a call that could not run at its anchor");
    }
  }
  // A delay past the clock's limit stops the arm at once.
  if (
    ((floor !== null && floor > CLOCK_LIMIT) || beyond) &&
    !(row.issues.length === 1 && row.issues[0] === "aborted")
  ) {
    refuse("A delay past the clock's limit ends its arm as Aborted at the delay");
  }
  const owing = [...parked.values()].some(([, owes]) => owes.length > 0);
  const immediate = owed !== null || queue.length > 0 || before > 0;
  const unfinished = pending.length > 0 || immediate || owing;
  if (unfinished && row.issues.length === 1 && row.issues[0] === "unhandled") {
    // A gather finishes before raising (R-GATHER-4). A signal outside
    // it can instead cancel a separate child's delay (ADR 0043), never
    // split a commit from its loss or interrupt an outage step.
    const gathered = owing || (pending.length > 0 && calls.get(current)?.gather === true);
    const delayed = pending.length === 0 ||
      row.events.findLast((e) => e.kind === "inject" && e.call === current)?.name === "delay";
    if (immediate || !delayed || !row.events.some((e) =>
      e.kind === "inject" && e.stop && e.name !== "replace" && (!gathered || !calls.get(e.call)?.gather)
    )) {
      refuse("An unhandled signal cannot leave a required injection or outage step unfinished");
    }
  }
  return [injected, unfinished];
}

/**
 * Replay a v1 or v1alpha1 trace; returns what attempts returns. For
 * distillation, retain the owner of each injection, even when a deferred
 * write lost its reply after another operation ran.
 */
function trace(row: Trial, plan: Experiment, owners?: Map<number, Event>): [boolean, boolean] {
  const schedule = new Schedule(plan, row.trial, row.arm === "treatment");
  const reads = new Set(plan.faults.filter((f) => f.kind === "replace").map((f) => f.operation));
  const loss = (n: number): boolean =>
    n >= 1 && n <= plan.faults.length && (plan.faults[n - 1] as Fault).kind === "response_loss";
  let call: Event | null = null;
  let committed: Event | null = null;
  let pending: number[] = [];
  let selectedLoss: number | null = null;
  let injected = false;
  // A call that defer let other calls pass can commit after them. held keeps
  // such calls, oldest first, with the response_loss each selected.
  let deferredCall = false;
  const held: [Event, number | null][] = [];
  // The engine records a selected response_loss right after the commit it follows.
  let owedLoss = false;
  let owedRule: number | null = null;
  row.events.forEach((event, position) => {
    if (owedLoss && !(event.kind === "inject" && loss(event.rule))) {
      refuse("A selected response_loss must follow its commit");
    }
    if (event.kind === "note") {
      // Notes take no part in the schedule.
    } else if (event.kind === "mark") {
      schedule.marks.add(event.name);
    } else if (event.kind === "call") {
      if (pending.length > 0) refuse("Selected injection missing after its call");
      if (schedule.calls >= plan.maxCalls || event.seq > 2029) {
        refuse("Recorded call exceeds the arm budget");
      }
      if (call !== null && deferredCall) held.push([call, selectedLoss]);
      call = event;
      deferredCall = false;
      const rules = schedule.enter(event.name, event.agent);
      pending = rules.filter(([, f]) => f.kind !== "response_loss").map(([i]) => i);
      const found = rules.find(([, f]) => f.kind === "response_loss");
      selectedLoss = found === undefined ? null : found[0];
    } else if (event.kind === "commit") {
      if (pending.length > 0) refuse("Commit must match a call");
      if (reads.has(event.name)) refuse("Commit cannot follow a read operation");
      if (call !== null && deferredCall) {
        held.push([call, selectedLoss]);
        call = null;
      }
      // The record does not name the call that committed. A selected
      // response_loss follows its commit at once, so the next event tells
      // which selection the committing call made. Calls with the same
      // operation, agent and selection are interchangeable; the current call
      // goes first because a held call it passed can still commit.
      const following = row.events[position + 1];
      const wanted =
        following !== undefined && following.kind === "inject" && loss(following.rule)
          ? following.rule - 1
          : null;
      const same = call !== null && call.name === event.name && call.agent === event.agent;
      const candidates = held
        .map((entry, n) => [entry, n] as const)
        .filter(([[c]]) => c.name === event.name && c.agent === event.agent)
        .map(([, n]) => n);
      if (same && (selectedLoss === wanted || !candidates.some((n) => (held[n] as [Event, number | null])[1] === wanted))) {
        committed = call;
        call = null;
        owedRule = selectedLoss;
      } else {
        const match = candidates.find((n) => (held[n] as [Event, number | null])[1] === wanted) ?? candidates[0];
        if (match === undefined) refuse("Commit must match a call");
        // An intervening non-deferred call must have finished before a held call resumed.
        call = null;
        [committed, owedRule] = held.splice(match, 1)[0]!;
      }
      owedLoss = owedRule !== null;
    } else if (event.kind === "inject") {
      const index = integer(event.rule, 1, plan.faults.length) - 1;
      const fault = plan.faults[index] as Fault;
      let source: Event | null;
      let expectedRule: number | null;
      if (fault.kind === "response_loss") {
        source = committed;
        expectedRule = owedRule;
      } else {
        source = call;
        expectedRule = pending.length > 0 ? (pending.shift() as number) : null;
      }
      if (
        source === null ||
        expectedRule !== index ||
        source.agent !== event.agent ||
        fault.kind !== event.name
      ) {
        refuse("Injection does not match schedule or phase");
      }
      owners?.set(event.seq, source);
      schedule.hits[index] = (schedule.hits[index] ?? 0) + 1;
      injected = true;
      if (fault.kind === "response_loss") {
        owedLoss = false;
        owedRule = null;
      }
      if (fault.kind === "defer") deferredCall = true;
      if (fault.kind === "fail" || fault.kind === "timeout" || fault.kind === "replace") {
        pending = [];
        call = null;
        deferredCall = false;
      }
    }
    if (event.kind !== "commit") committed = null;
  });
  return [injected, pending.length > 0 || owedLoss];
}

function verdict(row: Trial, plan: Experiment, legacy: boolean, control: readonly Fact[] | null): void {
  const [, expected] = evaluate(plan, row.events, row.metrics, {
    treatment: row.arm === "treatment",
    facts: row.facts,
    control,
  });
  const declared: string[] = [];
  let seenMiss = false;
  let lastCheck = 0;
  let lastMiss = 0;
  for (const issue of row.issues) {
    if (issue === "diverged") {
      if (row.issues.at(-1) !== issue) refuse("Divergence follows the checks and injections");
      declared.push(issue);
      continue;
    }
    const dash = issue.indexOf("-");
    const kind = dash < 0 ? issue : issue.slice(0, dash);
    const suffix = dash < 0 ? "" : issue.slice(dash + 1);
    if (!["miss", "unexposed", "check", "missing"].includes(kind)) {
      refuse("Unrecognized issue");
    }
    const rule = kind === "miss" || kind === "unexposed";
    const count = rule ? plan.faults.length : plan.checks.length;
    const number = Number(suffix);
    if (rule) {
      if (row.arm !== "treatment" || number > count || number <= lastMiss) {
        refuse(`Invalid or out-of-order issue ${issue}`);
      }
      seenMiss = true;
      lastMiss = number;
    } else {
      if (seenMiss || number <= lastCheck) {
        refuse(`Duplicate, conflicting or out-of-order issue ${issue}`);
      }
      // 0.1.0 numbered unnamed evaluators after the checks; only legacy records may refer past them.
      if (number > count && (!legacy || number > 256)) {
        refuse(`Issue ${issue} refers to no declared rule or check`);
      }
      lastCheck = number;
    }
    // Evaluator verdicts are attested by the host that ran them.
    if (rule || (number <= count && (plan.checks[number - 1] as Check).kind !== "evaluator")) {
      declared.push(issue);
    }
  }
  const status: Outcome = row.issues.some((i) => i.startsWith("check-"))
    ? "Failed"
    : row.issues.some((i) => i.startsWith("missing-") || i === "diverged")
      ? "Inconclusive"
      : row.issues.length > 0
        ? "Not Exercised"
        : "Passed";
  if (
    declared.length !== expected.length ||
    declared.some((issue, n) => issue !== expected[n]) ||
    status !== row.outcome
  ) {
    refuse("Verdict does not match recorded checks and injections");
  }
}

function count(data: Uint8Array, byte: number): number {
  let n = 0;
  // An index, not for...of: the iterator takes several times as long over a record of 100 MiB.
  for (let i = 0; i < data.length; i += 1) if (data[i] === byte) n += 1;
  return n;
}

/**
 * Reject input with more JSON containers or values than any valid record has,
 * before decoding: a small file of empty objects would otherwise cost GBs.
 */
export function withinStructure(data: Uint8Array): void {
  const rows = 200;
  const events = 2048;
  const text = 40 * 128;
  const declared = 32 * 6 + 32 * 4;
  const facts = 64;
  const decisions = 32;
  const script = 1 + 2 * (1 + 256);
  const objects = 64 + 32 + text + script + rows * (events + 2 + facts + decisions);
  const arrays = 64 + declared + text + script + rows * 4;
  // Per row: 10 commas per fact (#78) and 4 per decision.
  const values = 8192 + 32 * 64 + text + script * 16 + rows * (events * 9 + 322 + facts * 10 + decisions * 4);
  if (count(data, 0x7b) > objects || count(data, 0x5b) > arrays || count(data, 0x2c) > values) {
    refuse("Record has more entries than a valid record can have");
  }
}

/**
 * Refuse evidence of the preview of v3, which no later version reads
 * (ADR 0092), before anything else it states.
 */
function refusePreview(document: unknown): void {
  if (isObject(document) && get(document, "apiVersion") === PREVIEW) refuse(PREVIEW_EVIDENCE);
}

/** Read and verify a run.json record. */
export function readRecord(path: string): Run {
  const data = boundedRead(path, RECORD_LIMIT, "Record");
  withinStructure(data);
  const document = decode(utf8(data));
  refusePreview(document);
  if (data.length > V1_RECORD_LIMIT && get(document, "apiVersion") !== V3) {
    refuse(`Record too large: only a ${V3} record may exceed 96 MiB`);
  }
  return readRun(document, false, null);
}

function decisionsOf(row: Trial, operation: string, stopped?: ReadonlySet<number>): RecordedTurn[] {
  return modelTurns(row.events, operation, stopped).map((tools): RecordedTurn => {
    if (tools === null) return { error: "provider" };
    const names = tools.map((e) => e.name);
    return tools.some((e) => e.gather) ? { unordered: names.sort() } : names;
  });
}

/** Verify a run and project one pair onto its exact fault sites and payload-free model turns. */
export function distill(path: string, trial: number, operation = "model"): Experiment {
  const record = readRecord(path);
  if (record.apiVersion === LEGACY) refuse("Distillation needs a v1 or v3 run record");
  integer(trial, 1, record.design.trials);
  label(operation);
  const row = record.results.find((r) => r.trial === trial && r.arm === "treatment");
  if (
    !row ||
    (row.outcome !== "Failed" && row.outcome !== "Inconclusive") ||
    row.issues.includes("unhandled") ||
    row.issues.includes("exhausted") ||
    row.issues.some((i) => i.startsWith("miss-") || i.startsWith("unexposed-"))
  ) {
    refuse("Distill a non-passing treatment that reached a decision with every rule applied");
  }

  // A distilled rule names its agent and has no after condition. Count its
  // invocations from the start of the arm, not the source rule's first match.
  const counts = new Map<string, number>();
  const invocations = new Map<number, number>();
  const owners = new Map<number, Event>();
  if (record.apiVersion === VERSION) trace(row, record.design, owners);
  const stopped = new Set<number>();
  const faults: JsonObject[] = [];
  const custom = new Set<string>();
  for (const event of row.events) {
    if (event.kind === "call") {
      const key = `${event.name}\0${event.agent}`;
      const n = (counts.get(key) ?? 0) + 1;
      counts.set(key, n);
      invocations.set(event.seq, n);
    }
    if (event.kind !== "inject") continue;
    const source = record.design.faults[event.rule - 1]!;
    const call = owners.get(event.seq) ?? row.events[event.call - 1]!;
    // v1 has no stop field. Its injected model failures (e.g. rate_limit)
    // ended the request; delays and deferrals alone did not.
    if (event.stop ?? (source.kind !== "delay" && source.kind !== "defer")) stopped.add(call.seq);
    if (event.exposure !== null && event.exposure !== "applied") continue;
    if (source.kind === "outage") refuse("An outage cannot be placed on one invocation");
    if (faults.length === 16) refuse("Distill a treatment with 1..16 applied injections");
    custom.add(source.kind);
    faults.push({
      operation: call.name,
      agent: call.agent,
      invocation: invocations.get(call.seq),
      kind: source.kind,
      ...(source.ms === null ? {} : { ms: source.ms }),
      ...(source.value === null ? {} : { value: source.value }),
      ...(source.calls === null ? {} : { calls: source.calls }),
    });
  }
  // The verified treatment always follows the passing control of this trial.
  const paired = record.results.find((r) => r.trial === trial && r.arm === "control")!;
  const control = decisionsOf(paired, operation);
  const treatment = decisionsOf(row, operation, stopped);
  if (treatment.every((turn) => "error" in turn)) refuse("The treatment has no answered model request");
  const doc = record.design.definition();
  delete doc["tolerance"];
  delete doc["confidence"];
  Object.assign(doc, {
    apiVersion: V3, trials: 1, sampling: "scripted", faults, script: { operation, control, treatment },
  });
  const plan = Experiment.parse(doc, { custom });
  if (record.registered !== null) fits(plan, record.registered);
  return plan;
}

/** A canonical JSON text with sorted keys, in which true never stands for 1. */
function canonical(value: unknown): string {
  if (value instanceof JsonFloat) return `float:${value.lexeme}`;
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (isObject(value)) {
    const keys = Object.keys(value).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonical(value[k])}`).join(",")}}`;
  }
  return JSON.stringify(value) ?? "undefined";
}

/** @internal Equal JSON values of the same types, as Python compares json.dumps(sort_keys=True). */
export function same(a: unknown, b: unknown): boolean {
  return canonical(a) === canonical(b);
}

const CAMPAIGN = "perturb.dev/campaign/v1alpha1";
const MAX_CELLS = 100000;

function digest(value: unknown): string {
  return `sha256:${createHash("sha256").update(canonical(value), "utf8").digest("hex")}`;
}

function definitionDigest(design: Experiment): string {
  const { seed, trials, ...definition } = design.withHypothesis("redacted").definition();
  return digest(definition);
}

function alias(value: unknown): string {
  if (typeof value !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?![\s\S])/.test(value)) {
    refuse("Expected a short campaign alias, not a payload");
  }
  return value;
}

interface Cell {
  task: string;
  replicate: number;
  seed: number;
  trial: number;
}

function cellKey(cell: Cell): string {
  return `${cell.task}:${cell.replicate}:${cell.seed}:${cell.trial}`;
}

/** @internal An ordered cohort, not necessarily rectangular or sorted. */
export function readCampaign(document: unknown) {
  const obj = fields(
    document,
    "apiVersion name definition system dataset sampling tolerance confidence stopping exclusions cells",
  );
  const definition = obj["definition"];
  if (
    obj["apiVersion"] !== CAMPAIGN ||
    typeof definition !== "string" || !/^sha256:[0-9a-f]{64}(?![\s\S])/.test(definition) ||
    obj["sampling"] !== "independent" || obj["stopping"] !== "fixed" || obj["exclusions"] !== "none"
  ) {
    refuse("Expected a fixed independent campaign with a definition digest and no exclusions");
  }
  const name = alias(obj["name"]);
  if (!/^[A-Za-z]/.test(name)) refuse("A campaign name must start with an ASCII letter");
  const source = fields(obj["system"], "id revision");
  const data = fields(obj["dataset"], "id version");
  const system = { id: alias(source["id"]), revision: alias(source["revision"]) };
  const dataset = { id: alias(data["id"]), version: alias(data["version"]) };
  if (dataset.id.length > 63 || dataset.version.length > 63) {
    refuse("Dataset aliases must fit the manifest value limit");
  }
  const tolerance = integer(obj["tolerance"], 10, 9999);
  const confidence = integer(obj["confidence"], 5000, 9999);
  const seen = new Set<string>();
  const cells: Cell[] = [];
  for (const raw of items(obj["cells"], MAX_CELLS)) {
    const fieldsOfCell = fields(raw, "task replicate seed trial");
    const cell = {
      task: alias(fieldsOfCell["task"]),
      replicate: integer(fieldsOfCell["replicate"], 1, 1000),
      seed: integer(fieldsOfCell["seed"], 0, 1000000),
      trial: integer(fieldsOfCell["trial"], 1, 100),
    };
    const key = JSON.stringify([cell.task, cell.replicate, cell.trial]);
    if (seen.has(key)) refuse("Duplicate campaign cell");
    seen.add(key);
    cells.push(cell);
  }
  return {
    apiVersion: CAMPAIGN, name, definition, system, dataset,
    sampling: "independent", tolerance, confidence, stopping: "fixed", exclusions: "none", cells,
  };
}

/** @internal Expand the declared tasks before reading any observations. */
export function planCampaign(
  design: Experiment,
  tasks: readonly string[],
  replicates: number,
  system: { id: string; revision: string },
  dataset: { id: string; version: string },
) {
  if (design.sampling !== "independent" || design.tolerance === null) {
    refuse("A campaign needs independent sampling and a tolerance");
  }
  integer(replicates, 1, 1000);
  if (new Set(tasks).size !== tasks.length) refuse("Campaign tasks must be unique");
  const groups = tasks.length * replicates;
  integer(groups * design.trials, 1, MAX_CELLS);
  integer(design.seed + groups - 1, 0, 1000000);
  const cells: Cell[] = [];
  let seed = design.seed;
  for (const task of tasks) {
    for (let replicate = 1; replicate <= replicates; replicate++, seed++) {
      for (let trial = 1; trial <= design.trials; trial++) cells.push({ task, replicate, seed, trial });
    }
  }
  return readCampaign({
    apiVersion: CAMPAIGN, name: design.name, definition: definitionDigest(design), system, dataset,
    sampling: design.sampling, tolerance: design.tolerance, confidence: design.confidence,
    stopping: "fixed", exclusions: "none", cells,
  });
}

/** @internal A verified campaign result, keyed by task, replicate and trial. */
export function readCampaignResult(document: unknown) {
  const result = fields(
    document,
    "apiVersion name plan cells counts assurance verdict reasons",
  );
  const plan = result["plan"];
  const verdict = result["verdict"];
  if (
    result["apiVersion"] !== "perturb.dev/campaign-result/v1alpha1" ||
    typeof plan !== "string" ||
    !/^sha256:[0-9a-f]{64}(?![\s\S])/.test(plan) ||
    (verdict !== "passed" && verdict !== "violation" && verdict !== "incomplete")
  ) {
    refuse("Expected a verified campaign result");
  }
  const name = alias(result["name"]);
  if (!/^[A-Za-z]/.test(name)) refuse("A campaign name must start with an ASCII letter");
  const cells = items(result["cells"], MAX_CELLS);
  if (cells.length === 0) refuse("Campaign result must contain at least one cell");
  const keys = new Set<string>();
  const outcomes = new Map<string, boolean>();
  for (const raw of cells) {
    const cell = fields(raw, "task replicate seed trial outcome evaluated");
    const task = alias(cell["task"]);
    const replicate = integer(cell["replicate"], 1, 1000);
    integer(cell["seed"], 0, 1000000);
    const trial = integer(cell["trial"], 1, 100);
    const outcome = cell["outcome"];
    if (
      typeof outcome !== "string" ||
      !["Passed", "Failed", "Aborted", "Infrastructure Error", "Not Exercised", "Inconclusive", "absent", "duplicated"]
        .includes(outcome) ||
      typeof cell["evaluated"] !== "boolean" ||
      (cell["evaluated"] && outcome !== "Passed" && outcome !== "Failed")
    ) {
      refuse("Invalid campaign cell outcome");
    }
    const key = JSON.stringify([task, replicate, trial]);
    if (keys.has(key)) refuse("Duplicate campaign comparison cell");
    keys.add(key);
    if (cell["evaluated"]) outcomes.set(key, outcome === "Failed");
  }
  const counts = fields(result["counts"], "planned evaluated failed");
  if (
    integer(counts["planned"], 1, MAX_CELLS) !== cells.length ||
    integer(counts["evaluated"], 0, MAX_CELLS) !== outcomes.size ||
    integer(counts["failed"], 0, MAX_CELLS) !== [...outcomes.values()].filter(Boolean).length
  ) {
    refuse("Campaign result counts do not match its cells");
  }
  const assuranceResult = result["assurance"];
  const assuranceFields = ["bound", "confidence", "evaluated", "failed", "required", "verdict", "reason"];
  if (
    !isObject(assuranceResult) ||
    Object.keys(assuranceResult).length !== assuranceFields.length ||
    assuranceFields.some((key) => !has(assuranceResult, key))
  ) {
    refuse("Invalid campaign assurance");
  }
  const bound = integer(assuranceResult["bound"], 10, 9999);
  const confidence = integer(assuranceResult["confidence"], 5000, 9999);
  const assuranceEvaluated = integer(assuranceResult["evaluated"], 0, MAX_CELLS);
  const assuranceFailed = integer(assuranceResult["failed"], 0, MAX_CELLS);
  integer(assuranceResult["required"], 1, Number.MAX_SAFE_INTEGER);
  if (
    assuranceEvaluated !== outcomes.size ||
    assuranceFailed !== [...outcomes.values()].filter(Boolean).length ||
    assuranceResult["verdict"] !== verdict ||
    !(
      assuranceResult["reason"] === null ||
      (typeof assuranceResult["reason"] === "string" &&
        ["failure", "attrition", "repeated_seed", "too_few"].includes(assuranceResult["reason"]))
    ) ||
    (verdict === "passed" ? assuranceResult["reason"] !== null : assuranceResult["reason"] === null) ||
    (verdict === "violation" && assuranceResult["reason"] !== "failure") ||
    (verdict === "incomplete" && assuranceResult["reason"] === "failure")
  ) {
    refuse("Campaign assurance does not match its cells");
  }
  const reasons = result["reasons"];
  const allowedReasons = [
    "absent", "duplicated", "revision", "system", "dataset", "definition", "control",
    "exposure", "excluded", "task", "failure", "attrition", "repeated_seed", "too_few",
  ];
  if (
    !Array.isArray(reasons) ||
    reasons.length > 32 ||
    reasons.some((reason) => typeof reason !== "string" || !allowedReasons.includes(reason)) ||
    new Set(reasons).size !== reasons.length
  ) {
    refuse("Invalid campaign reasons");
  }
  const failed = [...outcomes.values()].filter(Boolean).length;
  const expectedAssurance = assurance(
    bound,
    confidence,
    cells.length,
    outcomes.size,
    failed,
    null,
    assuranceResult["reason"] === "too_few" || assuranceResult["reason"] === "repeated_seed" ? "passed" : verdict,
    reasons.includes("repeated_seed"),
  );
  if (!same(assuranceResult, expectedAssurance)) {
    refuse("Campaign assurance does not match its cells");
  }
  return {
    name,
    plan,
    verdict,
    keys,
    outcomes,
    planned: cells.length,
  };
}

const REASONS = ["absent", "duplicated", "revision", "system", "dataset", "definition", "control", "exposure", "excluded", "task"];
const CAMPAIGN_ENTRIES = new Set(["campaign", "system", "revision", "dataset", "task", "replicate", "excluded", "exclusion"]);

function bindings(plan: ReturnType<typeof readCampaign>, record: Run): string[] {
  const { design, manifest } = record;
  const issues: string[] = [];
  if (manifest["campaign"] !== plan.name) issues.push("task");
  if (manifest["revision"] !== plan.system.revision) issues.push("revision");
  if (manifest["system"] !== plan.system.id) issues.push("system");
  if (manifest["dataset"] !== `${plan.dataset.id}@${plan.dataset.version}`) issues.push("dataset");
  if (has(manifest, "excluded") || has(manifest, "exclusion")) issues.push("excluded");
  if (
    design.name !== plan.name || definitionDigest(design) !== plan.definition ||
    design.sampling !== plan.sampling || design.tolerance !== plan.tolerance || design.confidence !== plan.confidence
  ) {
    issues.push("definition");
  }
  return issues;
}

/** @internal Verify against the whole plan, not just the submitted sample. */
export function verifyCampaign(path: string, records: readonly string[]) {
  const data = boundedRead(path, 16 * 1024 * 1024, "Campaign plan");
  if (count(data, 0x7b) > 100003 || count(data, 0x5b) > 1 || count(data, 0x2c) > 400012) {
    refuse("Campaign plan has too many entries");
  }
  const plan = readCampaign(decode(utf8(data)));
  const expected = new Set(plan.cells.map(cellKey));
  const observed = new Map<string, Outcome | "duplicated">();
  const evaluated = new Set<string>();
  const issues = new Set<string>();
  const residues = new Set<number>();
  const receipts = new Set<string>();
  let system: string | undefined;
  let mixed = false;
  let violation = false;
  for (const file of records) {
    const record = readRecord(file);
    if (record.apiVersion !== V3) refuse(`Campaigns accept only ${V3} records`);
    // A repeated record may not have a single matching treatment key.
    const receipt = digest(record.document());
    if (receipts.has(receipt)) issues.add("duplicated");
    receipts.add(receipt);
    const { design, manifest } = record;
    const binding = bindings(plan, record);
    for (const reason of binding) issues.add(reason);
    residues.add(design.seed % 10000);
    const host = Object.fromEntries(Object.entries(manifest).filter(
      ([key]) => !CAMPAIGN_ENTRIES.has(key) && !key.startsWith("perturb."),
    ));
    const identity = canonical([record.variant, record.registered?.document() ?? null, host]);
    system ??= identity;
    if (identity !== system) mixed = true;
    const task = manifest["task"];
    const replicate = manifest["replicate"] ?? "";
    const identified = task !== undefined && /^[1-9][0-9]{0,3}$/.test(replicate);
    for (const row of record.results) {
      if (row.outcome === "Failed") violation = true;
      if (row.arm === "control" && row.outcome === "Passed") continue;
      const key = identified ? cellKey({ task, replicate: Number(replicate), seed: design.seed, trial: row.trial }) : "";
      if (!expected.has(key)) issues.add("task");
      const interrupted = row.outcome === "Aborted" || row.outcome === "Infrastructure Error";
      if (interrupted) issues.add("excluded");
      if (row.arm === "control") {
        issues.add("control");
        continue;
      }
      const problem = interrupted ? "excluded" : !exposedCount([row], design.faults.length) ? "exposure"
        : !evaluable(record, row) ? "excluded" : null;
      if (problem !== null) issues.add(problem);
      if (!expected.has(key)) continue;
      if (observed.has(key)) {
        issues.add("duplicated");
        observed.set(key, "duplicated");
        evaluated.delete(key);
      } else {
        observed.set(key, row.outcome);
        if (problem === null && binding.length === 0) evaluated.add(key);
      }
    }
  }
  if (mixed) {
    issues.add("system");
    evaluated.clear();
  }
  if (observed.size < expected.size) issues.add("absent");
  const failed = [...evaluated].filter((key) => observed.get(key) === "Failed").length;
  const counts = { planned: expected.size, evaluated: evaluated.size, failed };
  const value = assurance(
    plan.tolerance, plan.confidence, counts.planned, counts.evaluated, counts.failed, null,
    violation ? "violation" : issues.size ? "incomplete" : "passed", residues.size < records.length,
  );
  const reasons = REASONS.filter((reason) => issues.has(reason));
  if (reasons.length === 0 && value.reason !== null) reasons.push(value.reason);
  return {
    apiVersion: "perturb.dev/campaign-result/v1alpha1",
    name: plan.name,
    plan: digest(plan),
    cells: plan.cells.map((cell) => ({
      ...cell, outcome: observed.get(cellKey(cell)) ?? "absent", evaluated: evaluated.has(cellKey(cell)),
    })),
    counts,
    assurance: value,
    verdict: value.verdict,
    reasons,
  };
}

/** Verify a decoded record and return its run. */
export function readDocument(document: unknown): Run {
  refusePreview(document);
  return readRun(document, false, null);
}

/**
 * readDocument; with controls, a record of control arms only, as an
 * exploration's baseline holds (#54). An exploration's rows pass the
 * registered it read and fitted to its design.
 */
function readRun(document: unknown, controls: boolean, given: Registered | null): Run {
  if (!isObject(document)) refuse("Expected a JSON object");
  const version = get(document, "apiVersion");
  if (version !== VERSION && version !== LEGACY && version !== V3) {
    refuse("Unsupported record version");
  }
  const legacy = version === LEGACY;
  const withAttempts = version === V3;
  // 1.0.0 wrote v1 records without the derived verdict; 1.1 always writes it.
  const fit = withAttempts && given === null;
  const obj = fields(
    document,
    "apiVersion name target variant results design" + (legacy ? "" : " manifest") + (fit ? " registered" : ""),
    legacy ? "" : "verdict" + (withAttempts ? " assurance" : ""),
  );
  const registered = fit ? readRegistered(obj["registered"]) : given;
  const design = fields(
    obj["design"],
    "apiVersion name target hypothesis seed trials faults checks max_calls" +
      (legacy ? "" : " deadline_ms"),
    withAttempts ? "facts profile sampling tolerance confidence domains script" : "",
  );
  // A v3 design may name only the custom kinds its record registered.
  const kinds =
    registered !== null
      ? new Set(registered.kinds.keys())
      : new Set(
          items(design["faults"], 16)
            .filter(isObject)
            .map((f) => label(get(f, "kind"))),
        );
  const plan = Experiment.parse(design, { custom: kinds });
  if (
    !same(plan.definition(version), design) ||
    plan.name !== obj["name"] ||
    plan.target !== obj["target"] ||
    plan.hypothesis !== "redacted"
  ) {
    refuse("Record and design must match");
  }
  if (fit && registered !== null) fits(plan, registered);
  const provenance = legacy ? {} : readManifest(obj["manifest"]);
  const rows: Trial[] = [];
  let arm: Arm = "control";
  let number = 1;
  // Rows keep facts for declared facts or a profile (ADR 0026, ADR 0028).
  const evidence = plan.facts.length > 0 || plan.profile !== null;
  for (const raw of items(obj["results"], 200)) {
    const row = fields(raw, "trial arm outcome issues metrics events" + (evidence ? " facts decisions" : ""));
    const previous = rows[rows.length - 1];
    if (
      integer(row["trial"], 1, 100) !== number ||
      row["arm"] !== arm ||
      (previous !== undefined &&
        (previous.outcome === "Aborted" || previous.outcome === "Infrastructure Error"))
    ) {
      refuse("Invalid pair order");
    }
    const events: Event[] = [];
    const recorded = row["events"];
    if (!Array.isArray(recorded) || recorded.length > 2048) refuse("Invalid trace length");
    recorded.forEach((rawEvent: unknown, at: number) => {
      const seq = at + 1;
      const named = isObject(rawEvent) ? get(rawEvent, "kind") : undefined;
      const owner =
        withAttempts && (named === "inject" || named === "commit" || named === "unknown" || named === "complete");
      const event = fields(
        rawEvent,
        "seq kind name agent rule" +
          (owner ? " call" : "") +
          (owner && named === "inject" ? " stop exposure" : "") +
          (plan.timed ? " time" : ""),
        withAttempts && named === "call" ? "gather" : "",
      );
      const kind = label(event["kind"]);
      if (
        !["call", "commit", "mark", "inject", "note", "unknown", "outage", "release", "complete"].includes(kind) ||
        (kind === "note" && legacy) ||
        ((kind === "unknown" || kind === "complete") && !withAttempts) ||
        ((kind === "outage" || kind === "release") && !plan.timed) ||
        integer(event["seq"], 1, 2048) !== seq
      ) {
        refuse("Invalid event sequence");
      }
      // Written only for a call inside a gather with another member.
      if (has(event, "gather") && event["gather"] !== true) {
        refuse("A call states gather only when it was in one");
      }
      const rule = ["inject", "outage", "release", "complete"].includes(kind)
        ? integer(event["rule"], 1, 16)
        : integer(event["rule"], 0, 0);
      if (rule && arm === "control") refuse("Control cannot contain injections");
      const call = owner ? integer(event["call"], 1, seq - 1) : 0;
      const stop = owner && kind === "inject" ? event["stop"] : null;
      if (owner && kind === "inject" && typeof stop !== "boolean") {
        refuse("An injection states whether it ended its call");
      }
      const exposure = owner && kind === "inject" ? event["exposure"] : null;
      if (owner && kind === "inject" && !(typeof exposure === "string" && CUSTOM.includes(exposure))) {
        refuse("An injection states what it did to its call");
      }
      if (call && (events[call - 1] as Event).kind !== "call") {
        refuse("An injection or commit must name a call event");
      }
      events.push(
        new Event(
          seq,
          kind,
          label(event["name"]),
          label(event["agent"]),
          rule,
          call,
          typeof stop === "boolean" ? stop : null,
          typeof exposure === "string" ? exposure : null,
          has(event, "gather"),
          plan.timed ? integer(event["time"], 0, CLOCK_LIMIT) : null,
        ),
      );
    });
    const status = row["outcome"];
    const issues = row["issues"];
    const metrics = row["metrics"];
    if (
      typeof status !== "string" ||
      !(STATUS as readonly string[]).includes(status) ||
      !isObject(metrics) ||
      Object.keys(metrics).length > MAX_METRICS ||
      !Array.isArray(issues) ||
      issues.some(
        (i: unknown) =>
          typeof i !== "string" ||
          !/^(?:(?:check|missing|miss|unexposed)-[1-9][0-9]*|diverged|unhandled|aborted|deadline|infrastructure|exhausted)$/.test(
            i,
          ),
      ) ||
      (issues.length > 0) === (status === "Passed")
    ) {
      refuse("Invalid verdict or evidence");
    }
    if (status === "Passed" && arm === "treatment" && !events.some((e) => e.rule !== 0)) {
      refuse("A passing treatment needs injection evidence");
    }
    // A row that ended without a decision keeps no facts, as no metrics;
    // every other row states the decisions its facts give.
    const terminal =
      status === "Aborted" ||
      status === "Infrastructure Error" ||
      (issues.length === 1 && issues[0] === "unhandled") ||
      issues[issues.length - 1] === "exhausted";
    // A profile's operations are the registered ones, so this holds a
    // profiled row to its profile too.
    if (
      registered !== null &&
      events.some(
        (e) =>
          (e.kind === "call" && !registered.operations.has(e.name)) ||
          ((e.kind === "commit" || e.kind === "unknown") && registered.operations.get(e.name) !== "write"),
      )
    ) {
      refuse(
        "A row calls only registered operations, and only a registered write commits or leaves its effect unknown",
      );
    }
    const facts = evidence ? readFacts(plan, row["facts"], events.length) : [];
    if (terminal && facts.length > 0) {
      refuse("A row that ended without a decision keeps no facts");
    }
    // A treatment follows the passing control of its trial.
    const control = arm === "treatment" ? (rows[rows.length - 1] as Trial).facts : null;
    const expected = terminal ? [] : decide(plan, facts, control, events);
    const decisions = evidence ? readDecisions(row["decisions"], expected.length) : [];
    if (
      decisions.length !== expected.length ||
      decisions.some((d, n) => !d.equals(expected[n] as (typeof expected)[number]))
    ) {
      refuse("The decisions differ from what the row's facts show");
    }
    const values = new Map<string, number>();
    for (const [key, value] of inOrder(metrics)) {
      values.set(label(key), integer(value, 0, 1000000));
    }
    rows.push(
      new Trial(
        number,
        arm,
        status as Outcome,
        issues as string[],
        values,
        events,
        undefined,
        facts,
        decisions,
      ),
    );
    verify(rows[rows.length - 1] as Trial, plan, legacy, control);
    if (arm === "control" && status === "Passed" && !controls) {
      arm = "treatment";
    } else {
      number += 1;
      arm = "control";
    }
  }
  if (arm === "treatment") refuse("Missing treatment");
  const last = rows[rows.length - 1] as Trial;
  if (
    last.trial > plan.trials ||
    (last.trial !== plan.trials &&
      last.outcome !== "Infrastructure Error" &&
      last.outcome !== "Aborted")
  ) {
    refuse("Incomplete run: expected all planned trials");
  }
  const record = new Run(
    label(obj["name"]),
    label(obj["target"]),
    label(obj["variant"]),
    rows,
    plan,
    provenance,
    version,
    registered,
  );
  if (has(obj, "verdict") && obj["verdict"] !== record.verdict) {
    refuse("The recorded verdict does not match the evidence");
  }
  // Compared as canonical JSON text, so that true does not stand for 1 (ADR 0027).
  const assurance = record.assurance;
  if (
    has(obj, "assurance") !== (assurance !== null) ||
    (assurance !== null && !same(obj["assurance"], { ...assurance }))
  ) {
    refuse("The recorded assurance does not match the evidence");
  }
  return record;
}

function readManifest(raw: unknown): Record<string, string> {
  if (!isObject(raw) || Object.keys(raw).length > 40) refuse("Invalid manifest");
  const provenance: Record<string, string> = {};
  for (const [key, value] of inOrder(raw)) provenance[label(key)] = text(value, 128);
  return provenance;
}

function byName(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * What a perturb.dev/v3 record says the host registered, in ordinal
 * order (ADR 0052). fits then checks each name, capability, phase and count
 * as the runtime checked them when it ran.
 */
function readRegistered(raw: unknown): Registered {
  const obj = fields(raw, "operations kinds");
  const operations = obj["operations"];
  const kinds = obj["kinds"];
  if (!isObject(operations) || !isObject(kinds)) refuse("Registrations map operations and kinds");
  const listed = [inOrder(operations), inOrder(kinds)];
  if (listed.some((pairs) => !same(pairs.map(([k]) => k), pairs.map(([k]) => k).sort(byName)))) {
    refuse("Registrations are listed in ordinal order");
  }
  return new Registered(
    new Map(inOrder(operations).map(([k, v]): [string, Capability] => [k, v as Capability])),
    new Map(inOrder(kinds).map(([k, v]): [string, CustomPhase] => [k, v as CustomPhase])),
  );
}

/**
 * Refuse registrations the runtime would have refused (a name that is not a
 * label, an unknown capability or phase, a built-in kind, more than 256
 * operations or 64 kinds) and a design they could not have run: a fault on an
 * operation that was not registered, replace off a read, response_loss or a
 * committed check off a write, a domain member or a custom kind that was not
 * registered, a profile's operations other than the registered ones, or two
 * rules in one later phase of a call.
 */
function fits(plan: Experiment, registered: Registered): void {
  try {
    plan.validate(plan.target, registered.operations, {
      custom: new Set(registered.kinds.keys()),
      evaluators: new Set(plan.checks.filter((c) => c.kind === "evaluator").map((c) => String(c.name))),
      phases: registered.kinds,
    });
  } catch (error) {
    if (error instanceof ValidationError) {
      refuse(`The design does not fit what the record registered: ${error.message}`);
    }
    throw error;
  }
}

/**
 * Reject input with more JSON containers or values than a valid exploration
 * of its size has, before decoding. Every object of one takes at least 32
 * bytes; arrays are a few per candidate, one per searched call and two per
 * row, which takes more than 64 bytes.
 */
function withinExploration(data: Uint8Array): void {
  const size = Math.floor(data.length / 32);
  if (
    count(data, 0x7b) > size + 64 ||
    count(data, 0x5b) > 8 * MAX_BUDGET + 128 + size ||
    count(data, 0x2c) > Math.floor(data.length / 4) + 2 * MAX_BUDGET + 64
  ) {
    refuse("Exploration has more entries than a valid one can have");
  }
}

/**
 * Verify a perturb.dev/v3 explore.json and return its exploration.
 *
 * Each candidate's evidence must be a valid trace of its faults and agree with
 * its verdict, treatments and exposures. The search is then replayed from the
 * listed calls and the candidates' verdicts: the candidates must be the fault
 * sets it proposes, in that order, and the boundary, completeness, verdict and
 * findings must be the ones it derives. The calls each frontier lists must be
 * those its arms made, with the gathers and commits their events show. Only
 * the registrations and the offers at each call are taken as the host
 * declared them; the design, every row and every listed call must fit the
 * registrations.
 */
export function readExploration(path: string): Exploration {
  const data = boundedRead(path, RECORD_LIMIT, "Exploration");
  withinExploration(data);
  return readExplorationDocument(decode(utf8(data)));
}

function list(value: unknown, maximum: number): unknown[] {
  if (!Array.isArray(value) || value.length > maximum) {
    refuse(`Expected an array with at most ${maximum} elements`);
  }
  return value;
}

function flag(value: unknown): boolean {
  if (typeof value !== "boolean") refuse("Expected true or false");
  return value;
}

function choice<T extends string>(value: unknown, choices: readonly T[]): T {
  if (typeof value !== "string" || !(choices as readonly string[]).includes(value)) {
    refuse(`Expected one of ${choices.join(", ")}`);
  }
  return value as T;
}

const VERDICTS: readonly Verdict[] = ["passed", "violation", "incomplete"];
const CANDIDATE_VERDICTS: readonly CandidateVerdict[] = [...VERDICTS, "ineffective"];
const CAPABILITIES: readonly Capability[] = ["read", "write", "call"];
const ISSUE = /^(?:(check|missing|miss|unexposed)-([1-9][0-9]*)|diverged|unhandled|aborted|deadline|infrastructure|exhausted)$/;

/**
 * Whether an arm of a candidate with that many checks and rules can show the
 * issue: check-N and missing-N name a check, miss-N and unexposed-N a rule.
 */
function issue(value: unknown, checks: number, rules: number): boolean {
  const m = typeof value === "string" ? ISSUE.exec(value) : null;
  if (m === null) return false;
  if (m[1] === undefined) return true;
  const bound = m[1] === "check" || m[1] === "missing" ? checks : rules;
  return (m[2] as string).length <= 2 && Number(m[2]) <= bound;
}

/** A row with another trial number. */
function numbered(row: Trial, trial: number): Trial {
  return new Trial(trial, row.arm, row.outcome, row.issues, row.metrics, row.events, row.error, row.facts, row.decisions);
}

function siteKey(operation: string, agent: string, invocation: number): string {
  return `${operation}\u0000${agent}\u0000${invocation}`;
}

/**
 * What a perturb.dev/v3 row shows about each of its calls, by sequence
 * number: whether it was in a gather and whether it committed. The offers at
 * the k-th invocation of an operation by an agent are the host's declaration.
 */
function shown(row: Trial, offers: ReadonlyMap<string, ReadonlySet<string>>): Map<number, Facts> {
  const commits = new Set(row.events.filter((e) => e.kind === "commit").map((e) => e.call));
  const counts = new Map<string, number>();
  const facts = new Map<number, Facts>();
  for (const e of row.events) {
    if (e.kind !== "call") continue;
    const called = `${e.name}\u0000${e.agent}`;
    const n = (counts.get(called) ?? 0) + 1;
    counts.set(called, n);
    const fact = new Facts(e.gather, offers.get(siteKey(e.name, e.agent, n)) ?? new Set());
    fact.committed = commits.has(e.seq);
    facts.set(e.seq, fact);
  }
  return facts;
}

/**
 * The record of some rows of a candidate's design, read as run.json is; with
 * controls, of control arms only.
 */
function rowsOf(
  plan: Experiment,
  variant: string,
  results: unknown[],
  design: Experiment,
  registered: Registered,
  controls = false,
): readonly Trial[] {
  return readRun(
    {
      apiVersion: V3,
      name: plan.name,
      target: plan.target,
      variant,
      manifest: {},
      results,
      design: design.definition(),
    },
    controls,
    registered,
  ).results;
}

function readExtension(
  raw: unknown,
  plan: Experiment,
  candidates: readonly Candidate[],
  variant: string,
  extends_: (n: number) => boolean,
  registered: Registered,
): Extension {
  const obj = fields(raw, "after rows");
  const after = integer(obj["after"], 1, MAX_BUDGET);
  if (plan.trials === 1 || !extends_(after)) {
    refuse("Only a candidate the search extended has later trials");
  }
  const candidate = candidates[after - 1] as Candidate;
  const rows = list(obj["rows"], 2 * (plan.trials - 1));
  const numbers = rows.map((row) => integer(isObject(row) ? get(row, "trial") : undefined, 2, plan.trials));
  const read = rowsOf(
    plan,
    variant,
    rows.flatMap((row, n) => (isObject(row) ? [{ ...row, trial: (numbers[n] as number) - 1 }] : [])),
    plan.derive({ faults: candidate.faults, trials: plan.trials - 1 }),
    registered,
  );
  const later = read.map((row) => numbered(row, row.trial + 1));
  if (later.some((row) => row.outcome !== "Passed")) {
    refuse("A candidate that passed passed in every trial");
  }
  // The document now holds every arm of the candidate, so its exposures are
  // what those arms show.
  const arms = [...candidate.evidence, ...later];
  const size = candidate.faults.length;
  if (
    !same(
      exposures(arms, size).map((x) => x.document()),
      candidate.exposures.map((x) => x.document()),
    ) ||
    exposedCount(arms, size) !== candidate.exposed
  ) {
    refuse("A candidate's exposures must be the ones its arms show");
  }
  return new Extension(after, later);
}

function readCandidate(
  raw: unknown,
  design: JsonObject,
  plan: Experiment,
  custom: ReadonlySet<string>,
  variant: string,
  depth: number,
  registered: Registered,
): Candidate {
  const obj = fields(raw, "faults verdict treatments exposures exposed issues evidence");
  const faults = Experiment.parse({ ...design, faults: items(obj["faults"], depth) }, { custom }).faults;
  const verdict = choice(obj["verdict"], CANDIDATE_VERDICTS);
  const trials = plan.trials;
  const counts = fields(obj["treatments"], "passed failed missed");
  const treatments = new Treatments(
    integer(counts["passed"], 0, trials),
    integer(counts["failed"], 0, trials),
    integer(counts["missed"], 0, trials),
  );
  if (
    treatments.passed + treatments.failed + treatments.missed > trials ||
    (verdict === "violation") !== treatments.failed > 0 ||
    (verdict === "passed") !== (treatments.passed === trials)
  ) {
    refuse("A candidate's treatments must agree with its verdict");
  }
  const stated: Exposure[] = [];
  for (const item of items(obj["exposures"], faults.length)) {
    const x = fields(item, "applied ineffective unknown");
    stated.push(
      new Exposure(
        integer(x["applied"], 0, trials),
        integer(x["ineffective"], 0, trials),
        integer(x["unknown"], 0, trials),
      ),
    );
  }
  if (stated.length !== faults.length || stated.some((x) => x.applied + x.ineffective + x.unknown > trials)) {
    refuse("A candidate states one exposure per fault");
  }
  const exposed = integer(obj["exposed"], 0, Math.min(...stated.map((x) => x.applied)));
  // A treatment that passed or failed had every rule applied, and one that
  // missed a rule did not (#62).
  if (treatments.passed + treatments.failed > exposed || exposed + treatments.missed > trials) {
    refuse("A candidate's exposed treatments must include every one that passed or failed and none that missed");
  }
  const listed = list(obj["issues"], 128);
  const issues = listed.filter(
    (i): i is string => issue(i, plan.checks.length, faults.length) && (i !== "diverged" || plan.script !== null),
  );
  if (new Set(issues).size !== listed.length || (issues.length > 0) === (verdict === "passed")) {
    refuse("A candidate lists the issues of its arms that did not pass");
  }
  // Every treatment changed nothing exactly when every issue is a rule that
  // never applied, every treatment missed and no injection stayed unknown; a
  // candidate is ineffective exactly then (#50).
  const unexposed =
    issues.length > 0 &&
    issues.every((i) => i.startsWith("unexposed-")) &&
    treatments.passed === 0 &&
    treatments.failed === 0 &&
    treatments.missed === trials &&
    stated.every((x) => x.unknown === 0);
  if ((verdict === "ineffective") !== unexposed) {
    refuse("A candidate is ineffective exactly when every treatment changed nothing");
  }
  const rows = list(obj["evidence"], 2);
  // Each row's trial must be an integer before they are compared, so a list,
  // a boolean or a decimal is refused as what it is, as in Python.
  const numbers = rows.map((row) => integer(isObject(row) ? get(row, "trial") : undefined, 1, trials));
  if (numbers.some((n) => n !== numbers[0])) {
    refuse("Evidence is the arms of one trial");
  }
  let evidence: readonly Trial[] = [];
  if (rows.length > 0) {
    const trial = numbers[0] as number;
    const read = rowsOf(
      plan,
      variant,
      rows.flatMap((row) => (isObject(row) ? [{ ...row, trial: 1 }] : [])),
      plan.derive({ faults, trials: 1 }),
      registered,
    );
    evidence = read.map((row) => numbered(row, trial));
  }
  const size = faults.length;
  const blocked = blockers(plan);
  const treated = evidence.filter((row) => row.arm === "treatment");
  const shownIssues = evidence.filter((row) => row.outcome !== "Passed").flatMap((row) => row.issues);
  const passing = evidence.length > 0 && (evidence[0] as Trial).trial === 1 && treated.length === 1;
  const unchanged =
    passing && evidence.every((row) => (row.arm === "control" ? row.outcome === "Passed" : idle(row)));
  if (
    (verdict === "passed") !== (passing && shownIssues.length === 0) ||
    (verdict === "violation") !== evidence.some((row) => failed(row, size, blocked)) ||
    (verdict === "incomplete" && evidence.length > 0 && shownIssues.length === 0) ||
    (verdict === "ineffective" && !unchanged) ||
    !shownIssues.every((i) => issues.includes(i))
  ) {
    refuse("A candidate's evidence must show its verdict");
  }
  // The issues are listed as the arms showed them, trial by trial, so the
  // first trial's come first; with one trial the evidence holds every arm and
  // decides every count (#62).
  const first = [...new Set(shownIssues)];
  if (
    (evidence.length > 0 && (evidence[0] as Trial).trial === 1 && !same(issues.slice(0, first.length), first)) ||
    (evidence.length > 0 &&
      trials === 1 &&
      (!same(issues, first) ||
        !same(treatments, treatmentsOf(evidence, size, blocked)) ||
        !same(stated, exposures(evidence, size)) ||
        exposed !== exposedCount(evidence, size)))
  ) {
    refuse("A candidate's counts and issues must be the ones its arms show");
  }
  const kinds = ["applied", "ineffective", "unknown"] as const;
  const declared = stated.flatMap((x) => kinds.map((kind) => x[kind]));
  for (const row of treated) {
    const byRule = shownExposures(row);
    const counted: number[] = [];
    for (let n = 1; n <= size; n += 1) {
      for (const kind of kinds) counted.push(Number(byRule.get(n) === kind));
    }
    if (counted.some((a, n) => a > (declared[n] as number))) {
      refuse("A candidate's exposures must cover its evidence");
    }
  }
  if (exposedCount(treated, size) > exposed) {
    refuse("A candidate's exposures must cover its evidence");
  }
  return new Candidate(faults, verdict, issues, evidence, treatments, stated, exposed);
}

function readCall(raw: unknown, registered: Registered, plan: Experiment): SearchedCall {
  const obj = fields(raw, "after operation agent invocation ordinal capability committed concurrent offers", "phase");
  const kinds = registered.kinds;
  const offers = list(obj["offers"], kinds.size).map(label);
  const capability = choice(obj["capability"], CAPABILITIES);
  const committed = flag(obj["committed"]);
  const operation = label(obj["operation"]);
  const sorted = [...new Set(offers)].sort(byName);
  if (!same(offers, sorted) || !offers.every((k) => kinds.has(k))) {
    refuse("A call offers registered kinds, in ordinal order");
  }
  if (registered.operations.get(operation) !== capability) {
    refuse("A listed call has its operation's registered capability");
  }
  if (committed && capability !== "write") refuse("Only a write commits");
  return new SearchedCall(
    integer(obj["after"], 0, MAX_BUDGET),
    operation,
    label(obj["agent"]),
    integer(obj["invocation"], 1, plan.maxCalls),
    integer(obj["ordinal"], 0, plan.maxCalls),
    capability,
    committed,
    flag(obj["concurrent"]),
    offers,
    has(obj, "phase") ? choice(obj["phase"], CALL_PHASES) : null,
  );
}

/** The phases after which a call can take another effect (ADR 0066). */
const CALL_PHASES: readonly CustomPhase[] = ["admit", "dispatch", "response"];

/** Verify a decoded perturb.dev/v3 exploration and return it. */
export function readExplorationDocument(document: JsonObject): Exploration {
  refusePreview(document);
  if (get(document, "apiVersion") !== V3) {
    refuse(`Only ${V3} explorations record a boundary a reader can verify`);
  }
  const work = has(document, "work") ? bounded("work", document["work"], MAX_WORK) : null;
  if (has(document, "halt") && typeof document["halt"] !== "string") refuse(HALT_ERROR);
  const cursor = get(document, "stoppedAt");
  if (has(document, "stoppedAt") &&
      (typeof cursor !== "number" || !Number.isInteger(cursor) || cursor < 1 || cursor > 999_999_999)) {
    refuse(HALT_ERROR);
  }
  const stoppedAt = typeof cursor === "number" ? cursor : null;
  const obj = fields(
    document,
    "apiVersion name target variant depth budget control complete verdict " +
      "candidates findings varied boundary design registered manifest",
    "work halt stoppedAt",
  );
  const registered = readRegistered(obj["registered"]);
  const kinds = [...registered.kinds.keys()];
  const design = fields(
    obj["design"],
    "apiVersion name target hypothesis seed trials faults checks max_calls deadline_ms",
    "facts profile sampling tolerance confidence domains script",
  );
  const plan = Experiment.parse(design, { custom: new Set(kinds) });
  if (plan.sampling === "independent") refuse(SAMPLED);
  if (plan.profile !== null) refuse(PROFILED);
  if (
    plan.apiVersion !== V3 ||
    !same(orderedDefinition(plan.definition()), design) ||
    plan.name !== obj["name"] ||
    plan.target !== obj["target"] ||
    plan.hypothesis !== "redacted"
  ) {
    refuse("Exploration and design must match");
  }
  fits(plan, registered);
  const manifest = readManifest(obj["manifest"]);
  const boundary = fields(
    obj["boundary"],
    "baseline extended calls alone eligible attempted passed violation incomplete ineffective exposed omitted",
  );
  const alone = list(boundary["alone"], registered.operations.size).map(label);
  if (
    !same(alone, [...new Set(alone)].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))) ||
    !alone.every((a) => registered.operations.has(a))
  ) {
    refuse("The operations a search tries alone are registered ones, each once, in ordinal order");
  }
  const single: ReadonlySet<string> = new Set(alone);
  const variant = label(obj["variant"]);
  const depth = integer(obj["depth"], 1, MAX_DEPTH);
  const budget = integer(obj["budget"], 1, MAX_BUDGET);
  flag(obj["complete"]);
  const first = list(boundary["baseline"], 200);
  const baseline = first.length > 0 ? rowsOf(plan, variant, first, plan, registered, true) : [];
  const controls = baseline.filter((row) => row.arm === "control");
  const outcomes = new Set(controls.map((row) => row.outcome));
  const control: Verdict = outcomes.has("Failed")
    ? "violation"
    : controls.length === plan.trials && outcomes.size === 1 && outcomes.has("Passed")
      ? "passed"
      : "incomplete";
  if (choice(obj["control"], VERDICTS) !== control) {
    refuse("The baseline must show the control's verdict");
  }
  const custom = new Set(kinds);
  const candidates = list(obj["candidates"], budget).map((c) =>
    readCandidate(c, design, plan, custom, variant, depth, registered),
  );

  const extends_ = (n: number): boolean => {
    if (n === 0) return control === "passed";
    const candidate = candidates[n - 1];
    return (
      n <= candidates.length &&
      candidate !== undefined &&
      candidate.verdict === "passed" &&
      candidate.faults.length < depth &&
      !candidate.faults.some((f) => triedAlone(f, plan, single))
    );
  };

  const extended = list(boundary["extended"], budget).map((x) =>
    readExtension(x, plan, candidates, variant, extends_, registered),
  );
  const later = new Map(extended.map((x) => [x.after, x.rows]));
  const expected: number[] = [];
  for (let n = 1; n <= candidates.length; n += 1) if (plan.trials > 1 && extends_(n)) expected.push(n);
  if (!same(extended.map((x) => x.after), expected)) {
    refuse("The boundary holds the later trials of each candidate it extended, in order");
  }
  const calls = list(boundary["calls"], (budget + 1) * plan.maxCalls).map((c) => readCall(c, registered, plan));
  const varied: VariedCall[] = [];
  // Each frontier's arms (a trial each) make at most max_calls calls apiece,
  // and only those of the control and the candidates extended over several
  // trials can vary (#62).
  for (const raw of list(obj["varied"], (1 + extended.length) * plan.trials * plan.maxCalls)) {
    const entry = fields(raw, "after operation agent invocation trials");
    varied.push(
      new VariedCall(
        integer(entry["after"], 0, MAX_BUDGET),
        label(entry["operation"]),
        label(entry["agent"]),
        integer(entry["invocation"], 1, plan.maxCalls),
        integer(entry["trials"], 1, plan.trials - 1),
      ),
    );
  }
  const afters = calls.map((c) => c.after);
  const variedAfters = varied.map((v) => v.after);
  const ascending = (values: readonly number[]): boolean => values.every((v, n) => n === 0 || (values[n - 1] as number) <= v);
  if (
    !ascending(afters) ||
    !ascending(variedAfters) ||
    ![...new Set([...afters, ...variedAfters])].every(extends_)
  ) {
    refuse("Calls are listed after the control or a candidate that could extend, in order");
  }
  const listedSites = new Map<number, SearchedCall[]>();
  for (const call of calls) listedSites.set(call.after, [...(listedSites.get(call.after) ?? []), call]);
  const others = new Map<number, VariedCall[]>();
  for (const v of varied) others.set(v.after, [...(others.get(v.after) ?? []), v]);
  // Rebuild each frontier from the arms that made it: the definition's
  // controls for the first, a candidate's treatments for the others. Their
  // events show which calls committed and which were in a gather; only the
  // offers, which no record shows, come from the listed calls.
  for (let n = 0; n <= candidates.length; n += 1) {
    if (!extends_(n)) continue;
    const rows =
      n === 0
        ? controls
        : [...(candidates[n - 1] as Candidate).evidence, ...(later.get(n) ?? [])].filter((r) => r.arm === "treatment");
    const offers = new Map(
      (listedSites.get(n) ?? []).map((c) => [siteKey(c.operation, c.agent, c.invocation), new Set(c.offers)] as const),
    );
    const [every, some] = sites(
      rows.map((r) => [r, shown(r, offers)] as const),
      registered.operations,
      registered.kinds,
      plan.timed,
    );
    if (
      !same(
        every.map((s) => searched(n, s).document()),
        (listedSites.get(n) ?? []).map((c) => c.document()),
      ) ||
      !same(
        some.map(([s, k]) => new VariedCall(n, s.operation, s.agent, s.invocation, k).document()),
        (others.get(n) ?? []).map((v) => v.document()),
      )
    ) {
      refuse(
        n
          ? `The calls listed after candidate ${n} must be the ones its arms made`
          : "The calls listed after the control must be the ones it made",
      );
    }
  }

  const search = new Search(effects(plan, kinds, registered.kinds), single, work);
  const frontier = (n: number, prefix: readonly Fault[]): void => {
    const listed = listedSites.get(n);
    if (listed === undefined) return;
    search.add(
      prefix,
      listed.map(
        (c) =>
          new Site(
            c.operation,
            c.agent,
            c.invocation,
            c.capability,
            c.committed,
            c.concurrent,
            new Set(c.offers),
            c.ordinal,
            c.phase,
          ),
      ),
    );
  };
  if (control === "passed") frontier(0, []);
  for (const [ran, candidate] of candidates.entries()) {
    const proposal = search.next();
    if (proposal === null) refuse(search.cut !== null ? HALT_ERROR : `The search proposes no candidate ${ran + 1}`);
    if (!sameFaults(candidate.faults, proposal)) {
      refuse(`Candidate ${ran + 1} is not the fault set the search proposes next`);
    }
    search.ran(candidate.faults, candidate.verdict);
    if (extends_(ran + 1)) frontier(ran + 1, candidate.faults);
  }
  if (stoppedAt !== null && (stoppedAt < search.examined || (work !== null && stoppedAt >= work))) {
    refuse(HALT_ERROR);
  }
  const pending = search.drain(undefined, stoppedAt);
  const over = candidates.length >= budget;
  // A stop and the size of the record end a search alike; the document says
  // which (#62).
  const omitted = boundary["omitted"];
  const stated = isObject(omitted) ? get(omitted, "size") : undefined;
  const sized = !over && typeof stated === "number" && Number.isSafeInteger(stated) && stated > 0;
  const halt = search.halt(control, baseline, pending, over, sized);
  const complete = control === "passed" && halt === null;
  if (
    (stoppedAt !== null) !== (search.cut === "stop") ||
    (get(obj, "halt") ?? null) !== halt ||
    obj["complete"] !== complete
  ) {
    refuse(HALT_ERROR);
  }
  const exploration = new Exploration(
    plan,
    variant,
    depth,
    budget,
    control,
    candidates,
    complete,
    varied,
    boundaryOf(
      baseline,
      extended,
      calls,
      candidates,
      search,
      varied.length,
      over ? pending : 0,
      over || sized ? 0 : pending,
      sized ? pending : 0,
      alone,
    ),
    [],
    registered,
    manifest,
    work,
    halt,
    stoppedAt,
    search.examined,
  );
  // Compare the documents as canonical text, not as values: 7.0, true and 7
  // are not the integers the contract requires.
  if (!same(exploration.document(), document)) {
    if (search.cut !== null) refuse(HALT_ERROR);
    refuse(
      "The exploration's boundary, completeness, verdict or findings " +
        "differ from what its candidates show",
    );
  }
  return exploration;
}

export type { JsonObject };
