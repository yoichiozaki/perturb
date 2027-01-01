/**
 * Run a conformance/scripts workload through the TypeScript SDK (#32).
 *
 * The reference interpreter, conformance/oracle.py, defines the script
 * language; this module performs each step with the public session API, so a
 * record shows what the SDK did rather than what the oracle expects.
 */

import {
  ExperimentStopped,
  Fact,
  Injected,
  Receipt,
  Unchanged,
  phased,
  type Intervention,
  type Session,
} from "../src/index.js";

export interface Script {
  readonly name: string;
  readonly operations: Record<string, "read" | "write" | "call">;
  readonly steps: Step[];
  readonly metrics: Record<string, { size?: "ledger"; count?: string }>;
  readonly handlers?: Record<
    string,
    { effect: "fail" | "continue"; phase?: "admit" | "dispatch" | "response"; inside?: Step[] }
  >;
}

type Step = { [key: string]: unknown };

class State {
  readonly ledger = new Set<string>();
  readonly vars = new Map<string, string>();
  readonly counters = new Map<string, number>();
  readonly omitted = new Set<string>();
  readonly pending: Array<{ attempt: number; rule: number }> = [];
  /** The arm's session, which a custom handler is not given. */
  session: Session | null = null;
  readonly tasks = new Map<string, { release: () => void; work: Promise<void> }>();

  reset(session: Session): void {
    this.ledger.clear();
    this.vars.clear();
    this.counters.clear();
    this.omitted.clear();
    this.pending.length = 0;
    this.session = session;
    this.tasks.clear();
  }
}

export function scenario(
  script: Script,
  interventions: Map<string, Intervention> = new Map(),
): (s: Session) => Promise<Map<string, number>> {
  const fields = ["name", "operations", "steps", "metrics"];
  if (
    Object.keys(script).some((key) => !fields.includes(key) && key !== "handlers") ||
    fields.some((key) => !has(script as unknown as Step, key))
  ) {
    throw new Error("Invalid script fields");
  }
  if (Object.values(script.operations).some((value) => !["read", "write", "call"].includes(value))) {
    throw new Error("Unknown capability");
  }
  for (const spec of Object.values(script.metrics)) {
    if (
      Object.keys(spec).length !== 1 ||
      !(spec.size === "ledger" || typeof spec.count === "string")
    ) {
      throw new Error("Unknown metric");
    }
  }
  for (const [name, spec] of Object.entries(script.handlers ?? {})) {
    if (
      ["fail", "timeout", "delay", "defer", "replace", "response_loss", "outage", "late", "redeliver"].includes(name) ||
      !["fail", "continue"].includes(spec.effect) ||
      Object.keys(spec).some((key) => !["effect", "phase", "inside"].includes(key))
    ) {
      throw new Error("Invalid custom handler");
    }
    validateInside(spec.inside ?? [], ["observe"]);
  }
  const state = new State();
  for (const [name, spec] of Object.entries(script.handlers ?? {})) {
    const handler: Intervention = async (context) => {
      for (const step of spec.inside ?? []) observe(state.session as Session, step);
      if (spec.effect === "fail") return "fail";
      state.vars.set(context.fault.kind, "yes");
      state.pending.push({ attempt: context.attempt, rule: context.rule });
      return "continue";
    };
    interventions.set(name, spec.phase === undefined || spec.phase === "admit" ? handler : phased(spec.phase, handler));
  }
  validateSteps(script.steps);
  return async (s) => {
    state.reset(s);
    await block(s, state, script.steps);
    const metrics = new Map<string, number>();
    for (const [name, spec] of Object.entries(script.metrics)) {
      if (state.omitted.has(name)) continue;
      metrics.set(
        name,
        spec.size !== undefined ? state.ledger.size : (state.counters.get(spec.count as string) ?? 0),
      );
    }
    return metrics;
  };
}

async function block(s: Session, state: State, steps: readonly Step[]): Promise<void> {
  for (const step of steps) await perform(s, state, step);
}

const has = (step: Step, key: string): boolean => Object.prototype.hasOwnProperty.call(step, key);

const slots = ["subject", "value", "revision", "actor", "unit", "source"] as const;

const shapes: Record<string, readonly [readonly string[], readonly string[]]> = {
  mark: [["mark"], ["agent"]],
  note: [["note"], ["agent"]],
  read: [["read"], ["value", "posted", "into", "agent", "unchanged", "inside"]],
  write: [["write", "key", "commit"], ["agent", "inside", "again", "into"]],
  settle: [["settle"], []],
  call: [["call"], ["agent", "inside"]],
  observe: [["observe"], [...slots, "complete", "times", "states"]],
  spawn: [["spawn", "steps"], []],
  join: [["join"], []],
  attempt: [["attempt"], []],
  omit: [["omit"], []],
  set: [["set", "to"], []],
  count: [["count"], []],
  if: [["if", "is", "then"], ["else"]],
  try: [["try", "catch"], ["kind", "all"]],
  gather: [["gather"], []],
  wait: [["wait"], []],
  expose: [["expose"], []],
};

function validateSteps(steps: readonly Step[]): void {
  for (const step of steps) {
    const heads = Object.keys(shapes).filter((key) => has(step, key));
    if (heads.length !== 1) throw new Error("Unknown or ambiguous step");
    const kind = heads[0] as string;
    const [required, optional] = shapes[kind] as readonly [readonly string[], readonly string[]];
    if (
      required.some((key) => !has(step, key)) ||
      Object.keys(step).some((key) => !required.includes(key) && !optional.includes(key))
    ) {
      throw new Error("Invalid step fields");
    }
    if (kind === "read" && has(step, "value") === has(step, "posted")) {
      throw new Error("A read requires exactly one of value and posted");
    }
    if (kind === "read" && has(step, "unchanged") && typeof step["unchanged"] !== "boolean") {
      throw new Error("unchanged is boolean");
    }
    if (kind === "expose" && step["expose"] !== "applied" && step["expose"] !== "ineffective") {
      throw new Error("An exposure report is applied or ineffective");
    }
    if (kind === "wait" && (!Number.isSafeInteger(step["wait"]) || (step["wait"] as number) < 0)) {
      throw new Error("A wait needs a nonnegative integer");
    }
    if (kind === "write" && !["fresh", "never", "unknown"].includes(step["commit"] as string)) {
      throw new Error("A write commits fresh, never or unknown");
    }
    if (kind === "write" && has(step, "again")) {
      const again = step["again"] as Step;
      if (
        again === null || typeof again !== "object" || Array.isArray(again) ||
        Object.keys(again).some((key) => !["key", "commit", "when"].includes(key)) ||
        typeof again["key"] !== "string" ||
        !["fresh", "never", "unknown", "raise"].includes(again["commit"] as string) ||
        (has(again, "when") && typeof again["when"] !== "string")
      ) {
        throw new Error("Invalid second delivery");
      }
    }
    if (kind === "settle" && step["settle"] !== true) throw new Error("A settle step states true");
    if ((kind === "attempt" || kind === "omit") && typeof step[kind] !== "string") {
      throw new Error(`${kind} names a counter or a metric`);
    }
    if (kind === "read" && has(step, "inside") && has(step, "unchanged")) {
      throw new Error("An unchanged read has no inside");
    }
    if (kind === "read" || kind === "write" || kind === "call") {
      const more = kind === "read" ? [] : ["attempt", "spawn", "join", "settle"];
      validateInside((step["inside"] as Step[] | undefined) ?? [], ["observe", ...more]);
    } else if (kind === "spawn") {
      validateInside(step["steps"] as Step[], ["observe", "settle"]);
    } else if (kind === "observe") {
      const times = step["times"] ?? 1;
      if (
        typeof step["observe"] !== "string" ||
        slots.some((slot) => !Number.isSafeInteger(step[slot] ?? 0)) ||
        typeof (step["complete"] ?? true) !== "boolean" ||
        !Number.isSafeInteger(times) ||
        (times as number) < 1 ||
        (times as number) > 64 ||
        !["anchor", "call"].includes((step["states"] as string | undefined) ?? "call")
      ) {
        throw new Error("Invalid fact");
      }
    }
    if (kind === "if") {
      validateSteps(step["then"] as Step[]);
      validateSteps((step["else"] as Step[] | undefined) ?? []);
    } else if (kind === "try") {
      validateSteps(step["try"] as Step[]);
      validateSteps(step["catch"] as Step[]);
    } else if (kind === "gather") {
      for (const body of step["gather"] as Step[][]) {
        if (body.length === 0 || !starts(body[0] as Step)) throw new Error("A member starts with an operation or virtual wait");
        validateSteps(body);
      }
    }
  }
}

function validateInside(steps: readonly Step[], allowed: readonly string[]): void {
  if (steps.some((step) => !allowed.some((key) => has(step, key)))) {
    throw new Error(`Only ${allowed.join(", ")} steps can run here`);
  }
  validateSteps(steps);
}

function starts(step: Step): boolean {
  if (["read", "write", "call"].some((key) => has(step, key))) return true;
  if (has(step, "wait")) return true;
  const body = step["try"] as Step[] | undefined;
  return body !== undefined && body.length > 0 && starts(body[0] as Step);
}

function observe(s: Session, step: Step): void {
  const stated = Object.fromEntries([...slots, "complete"].filter((key) => has(step, key)).map((key) => [key, step[key]]));
  const states = has(step, "states") ? { [step["states"] as string]: 1 } : {};
  const fact = new Fact(step["observe"] as string, { ...stated, ...states });
  for (let times = (step["times"] as number | undefined) ?? 1; times > 0; times -= 1) s.observe(fact);
}

async function perform(s: Session, state: State, step: Step): Promise<void> {
  const agent = { agent: (step["agent"] as string | undefined) ?? "agent" };
  // The steps that an operation's action runs before it returns.
  const inside = (): Promise<void> => block(s, state, (step["inside"] as Step[] | undefined) ?? []);
  if (has(step, "mark")) {
    s.mark(step["mark"] as string, agent);
  } else if (has(step, "note")) {
    s.note(step["note"] as string, agent);
  } else if (has(step, "read")) {
    const result = await s.read(
      step["read"] as string,
      async () => {
        const posted = state.ledger.has(step["posted"] as string) ? "yes" : "no";
        await inside();
        return has(step, "posted") ? posted : String(step["value"]);
      },
      {
        ...agent,
        ...(step["unchanged"] === true || has(step, "inside")
          ? {
              replacement: (value: string) => {
                for (const inner of (step["inside"] as Step[] | undefined) ?? []) observe(s, inner);
                if (step["unchanged"] === true && value === String(step["value"])) throw new Unchanged();
                return value;
              },
            }
          : {}),
      },
    );
    if (has(step, "into")) state.vars.set(step["into"] as string, result);
  } else if (has(step, "write")) {
    let delivered = false;
    const reply = await s.write(
      step["write"] as string,
      async () => {
        let write = delivered && has(step, "again") ? (step["again"] as Step) : step;
        delivered = true;
        if (has(write, "when") && state.vars.get(write["when"] as string) !== "yes") write = step;
        if (write["commit"] === "raise") throw new Error("The duplicate failed");
        const key = write["key"] as string;
        let committed = false;
        if (write["commit"] !== "never") {
          committed = !state.ledger.has(key);
          state.ledger.add(key);
        }
        await inside();
        return write["commit"] === "unknown" ? Receipt.unknown(key) : new Receipt(key, committed);
      },
      agent,
    );
    if (has(step, "into")) state.vars.set(step["into"] as string, reply);
  } else if (has(step, "settle")) {
    await s.settle();
  } else if (has(step, "call")) {
    await s.call(step["call"] as string, inside, agent);
  } else if (has(step, "observe")) {
    observe(s, step);
  } else if (has(step, "spawn")) {
    let release = (): void => {};
    const released = new Promise<void>((resolve, reject) => {
      release = resolve;
      // JavaScript cannot cancel a promise, so the end of the arm releases a task that nothing joined.
      s.signal.addEventListener("abort", () => reject(s.signal.reason as Error), { once: true });
    });
    const work = s.spawn(async () => {
      await released;
      await block(s, state, step["steps"] as Step[]);
    });
    state.tasks.set(step["spawn"] as string, { release, work });
  } else if (has(step, "join")) {
    const task = state.tasks.get(step["join"] as string);
    if (task !== undefined) {
      state.tasks.delete(step["join"] as string);
      task.release();
      await task.work;
    }
  } else if (has(step, "attempt")) {
    state.counters.set(step["attempt"] as string, s.attempt ?? 0);
  } else if (has(step, "omit")) {
    state.omitted.add(step["omit"] as string);
  } else if (has(step, "set")) {
    state.vars.set(step["set"] as string, step["to"] as string);
  } else if (has(step, "count")) {
    const name = step["count"] as string;
    state.counters.set(name, (state.counters.get(name) ?? 0) + 1);
  } else if (has(step, "if")) {
    const chosen =
      state.vars.get(step["if"] as string) === step["is"]
        ? (step["then"] as Step[])
        : ((step["else"] as Step[] | undefined) ?? []);
    await block(s, state, chosen);
  } else if (has(step, "try")) {
    try {
      await block(s, state, step["try"] as Step[]);
    } catch (error) {
      if (error instanceof Injected) {
        if (has(step, "kind")) state.vars.set(step["kind"] as string, error.kind);
      } else if (!step["all"] || error instanceof ExperimentStopped) {
        throw error;
      }
      await block(s, state, step["catch"] as Step[]);
    }
  } else if (has(step, "gather")) {
    await s.gather(...(step["gather"] as Step[][]).map((body) => () => block(s, state, body)));
  } else if (has(step, "wait")) {
    await s.clock.sleep(step["wait"] as number);
  } else if (has(step, "expose")) {
    const pending = state.pending.shift();
    if (pending === undefined) throw new Error("No custom exposure is pending");
    s.expose(pending.attempt, pending.rule, step["expose"] === "applied");
  } else {
    throw new Error(`Unknown step ${JSON.stringify(step)}`);
  }
}
