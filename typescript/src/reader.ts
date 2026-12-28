/** Bounded, strict record reader: it recomputes every verdict from the evidence. */

import {
  Event,
  MAX_METRICS,
  Run,
  Schedule,
  Trial,
  evaluate,
  type Arm,
  type Transition,
} from "./engine.js";
import {
  CLOCK_LIMIT,
  Experiment,
  JsonFloat,
  LEGACY,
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
  profileOf,
  text,
  utf8,
  type Check,
  type Fault,
  type JsonObject,
  type Outcome,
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
  ["replace", ["applied"]],
  ["response_loss", ["applied"]],
  ["delay", ["applied"]],
  ["defer", ["applied", "ineffective"]],
  ["outage", ["applied"]],
]);
const CUSTOM = ["applied", "ineffective", "unknown"];

/** Whether a built-in effect ends the call it is injected into. */
const ENDS: ReadonlyMap<string, boolean> = new Map([
  ["fail", true],
  ["timeout", true],
  ["replace", true],
  ["response_loss", true],
  ["delay", false],
  ["defer", false],
  ["outage", true],
]);

const INCOMPLETE: ReadonlyMap<string, Outcome> = new Map([
  ["aborted", "Aborted"],
  ["deadline", "Aborted"],
  ["infrastructure", "Infrastructure Error"],
  ["unhandled", "Failed"],
]);

function verify(row: Trial, plan: Experiment, legacy: boolean, control: readonly Fact[] | null): void {
  const [injected, unfinished] = (plan.apiVersion === V3 ? attempts : trace)(row, plan);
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
 * Replay a v3alpha1 trace, where every injection and commit names its call.
 * Returns whether the arm injected and whether a selected injection is still
 * owed at the end. A call runs alone until it defers or ends, so its
 * injections follow it before any other call or commit; a deferred call can
 * commit later, after calls it let pass.
 */
function attempts(row: Trial, plan: Experiment): [boolean, boolean] {
  const schedule = new Schedule(plan, row.trial, row.arm === "treatment");
  const reads = new Set(plan.faults.filter((f) => f.kind === "replace").map((f) => f.operation));
  // An arm that ended early can leave a custom handler unresolved: its
  // injection still claims to stop the call, and nobody knows what it did.
  const ended =
    row.issues.length === 1 && ["aborted", "deadline", "infrastructure"].includes(row.issues[0] as string);
  const calls = new Map<number, Event>();
  const losses = new Map<number, [number, Fault][]>();
  // A call may commit while it is eligible: it is current or deferred, it has
  // recorded every selected injection, no injection ended it and it has not
  // committed yet. The current call holds the arm's lock; it ends when another
  // call starts or another call commits, unless it deferred.
  const eligible = new Set<number>();
  const deferred = new Set<number>();
  let current = 0;
  let pending: number[] = [];
  let owed: [number, number] | null = null;
  let injected = false;
  // Calls whose deferral is recorded as applied while only notes, transitions
  // and their own injections have been recorded since: a deferral is applied
  // only if a mark or an event of another call happened while it held its
  // call, and it holds the call before the call ends.
  let quiet = new Set<number>();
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

  const leave = (): void => {
    if (!deferred.has(current)) eligible.delete(current);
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

  for (const event of row.events) {
    if (owed !== null && (event.kind !== "inject" || event.call !== owed[0])) {
      refuse("A selected response_loss must follow its commit");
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
    const own = ["inject", "commit", "unknown"].includes(event.kind) ? event.call : 0;
    if ((event.kind === "commit" || event.kind === "unknown") && quiet.has(own)) {
      refuse(
        "A deferral recorded as applied needs a mark or another call's event before its call ends",
      );
    }
    quiet = quiet.has(own) ? new Set([own]) : new Set();
    if (event.kind === "mark") {
      queue = schedule.marked(event.name);
      continue;
    }
    if (event.kind !== "inject" && pending.length > 0) {
      refuse("Selected injection missing after its call");
    }
    if (event.kind === "call") {
      if (schedule.calls >= plan.maxCalls || event.seq - before > 2029) {
        refuse("Recorded call exceeds the arm budget");
      }
      if (before === 0 && schedule.entering().length > 0) {
        refuse("Outage transition missing before a call");
      }
      before = 0;
      leave();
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
    } else if (event.kind === "commit" || event.kind === "unknown") {
      // An unknown effect ends its call where a commit would, but no
      // response_loss follows it.
      const target = calls.get(event.call);
      if (
        target === undefined ||
        !eligible.has(event.call) ||
        target.name !== event.name ||
        target.agent !== event.agent ||
        reads.has(event.name)
      ) {
        refuse("Commit must match an open call");
      }
      if (current !== event.call) leave();
      eligible.delete(event.call);
      current = 0;
      const lost =
        event.kind === "commit" ? schedule.lost(losses.get(event.call) ?? []) : null;
      if (lost !== null) owed = [event.call, lost];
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
        !allowed.includes(event.exposure as string) ||
        (event.stop === true &&
          event.exposure !== "applied" &&
          !(ended && !EXPOSURES.has(fault.kind) && event.exposure === "unknown"))
      ) {
        refuse("Injection does not match schedule or phase");
      }
      schedule.hits[index] = (schedule.hits[index] ?? 0) + 1;
      injected = true;
      owed = null;
      if (fault.kind === "outage") queue = schedule.struck(index);
      if (timed && fault.kind === "delay") {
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
        deferred.add(source.seq);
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
  return [injected, pending.length > 0 || owed !== null || queue.length > 0 || before > 0];
}

/** Replay a v1 or v1alpha1 trace; returns what attempts returns. */
function trace(row: Trial, plan: Experiment): [boolean, boolean] {
  const schedule = new Schedule(plan, row.trial, row.arm === "treatment");
  const reads = new Set(plan.faults.filter((f) => f.kind === "replace").map((f) => f.operation));
  const loss = (n: number): boolean =>
    n >= 1 && n <= plan.faults.length && (plan.faults[n - 1] as Fault).kind === "response_loss";
  let call: Event | null = null;
  let lastCommit: Event | null = null;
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
        call = null;
        owedRule = selectedLoss;
      } else {
        const match = candidates.find((n) => (held[n] as [Event, number | null])[1] === wanted) ?? candidates[0];
        if (match === undefined) refuse("Commit must match a call");
        // An intervening non-deferred call must have finished before a held call resumed.
        call = null;
        owedRule = (held.splice(match, 1)[0] as [Event, number | null])[1];
      }
      owedLoss = owedRule !== null;
    } else if (event.kind === "inject") {
      const index = integer(event.rule, 1, plan.faults.length) - 1;
      const fault = plan.faults[index] as Fault;
      let source: Event | null;
      let expectedRule: number | null;
      if (fault.kind === "response_loss") {
        source = lastCommit;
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
    lastCommit = event.kind === "commit" ? event : null;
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
    : row.issues.some((i) => i.startsWith("missing-"))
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
  for (const b of data) if (b === byte) n += 1;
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
  const objects = 64 + 32 + text + rows * (events + 2 + facts + decisions);
  const arrays = 64 + declared + text + rows * 4;
  const values = 8192 + 32 * 64 + text + rows * (events * 9 + 322 + facts * 9 + decisions * 4);
  if (count(data, 0x7b) > objects || count(data, 0x5b) > arrays || count(data, 0x2c) > values) {
    refuse("Record has more entries than a valid record can have");
  }
}

export const RECORD_LIMIT = 96 * 1024 * 1024;

/** Read and verify a run.json record. */
export function readRecord(path: string): Run {
  const data = boundedRead(path, RECORD_LIMIT, "Record");
  withinStructure(data);
  return readDocument(decode(utf8(data)));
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

function same(a: unknown, b: unknown): boolean {
  return canonical(a) === canonical(b);
}

/** Verify a decoded record and return its run. */
export function readDocument(document: unknown): Run {
  if (!isObject(document)) refuse("Expected a JSON object");
  const version = get(document, "apiVersion");
  if (version !== VERSION && version !== LEGACY && version !== V3) {
    refuse("Unsupported record version");
  }
  const legacy = version === LEGACY;
  const withAttempts = version === V3;
  // 1.0.0 wrote v1 records without the derived verdict; 1.1 always writes it.
  const obj = fields(
    document,
    "apiVersion name target variant results design" + (legacy ? "" : " manifest"),
    legacy ? "" : "verdict" + (withAttempts ? " assurance" : ""),
  );
  const design = fields(
    obj["design"],
    "apiVersion name target hypothesis seed trials faults checks max_calls" +
      (legacy ? "" : " deadline_ms"),
    withAttempts ? "facts profile sampling tolerance confidence domains" : "",
  );
  const kinds = new Set(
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
  const provenance: Record<string, string> = {};
  if (!legacy) {
    const entries = obj["manifest"];
    if (!isObject(entries) || Object.keys(entries).length > 40) refuse("Invalid manifest");
    for (const [key, value] of inOrder(entries)) {
      provenance[label(key)] = text(value, 128);
    }
  }
  const rows: Trial[] = [];
  let arm: Arm = "control";
  let number = 1;
  // Rows keep facts for declared facts or a profile (ADR 0026, ADR 0028).
  const evidence = plan.facts.length > 0 || plan.profile !== null;
  const profiled = plan.profile !== null ? profileOf(plan.profile.name) : null;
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
      const owner = withAttempts && (named === "inject" || named === "commit" || named === "unknown");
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
        !["call", "commit", "mark", "inject", "note", "unknown", "outage", "release"].includes(kind) ||
        (kind === "note" && legacy) ||
        (kind === "unknown" && !withAttempts) ||
        ((kind === "outage" || kind === "release") && !plan.timed) ||
        integer(event["seq"], 1, 2048) !== seq
      ) {
        refuse("Invalid event sequence");
      }
      // Written only for a call inside a gather with another member.
      if (has(event, "gather") && event["gather"] !== true) {
        refuse("A call states gather only when it was in one");
      }
      const rule = ["inject", "outage", "release"].includes(kind)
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
          !/^(?:(?:check|missing|miss|unexposed)-[1-9][0-9]*|unhandled|aborted|deadline|infrastructure)$/.test(i),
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
      (issues.length === 1 && issues[0] === "unhandled");
    if (
      profiled !== null &&
      events.some(
        (e) =>
          (e.kind === "call" && !profiled.operations.has(e.name)) ||
          (e.kind === "commit" && profiled.operations.get(e.name) !== "write"),
      )
    ) {
      refuse("The row calls an operation outside its profile");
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
    if (arm === "control" && status === "Passed") {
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

export type { JsonObject };
