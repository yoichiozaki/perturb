/**
 * Run a conformance/scripts workload through the TypeScript SDK (#32).
 *
 * The reference interpreter, conformance/oracle.py, defines the script
 * language; this module performs each step with the public session API, so a
 * record shows what the SDK did rather than what the oracle expects.
 */

import { ExperimentStopped, Injected, Receipt, type Session } from "../src/index.js";

export interface Script {
  readonly name: string;
  readonly operations: Record<string, "read" | "write" | "call">;
  readonly steps: Step[];
  readonly metrics: Record<string, { size?: "ledger"; count?: string }>;
}

type Step = { [key: string]: unknown };

class State {
  readonly ledger = new Set<string>();
  readonly vars = new Map<string, string>();
  readonly counters = new Map<string, number>();
}

export function scenario(script: Script): (s: Session) => Promise<Map<string, number>> {
  return async (s) => {
    const state = new State();
    await block(s, state, script.steps);
    const metrics = new Map<string, number>();
    for (const [name, spec] of Object.entries(script.metrics)) {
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

async function perform(s: Session, state: State, step: Step): Promise<void> {
  const agent = { agent: (step["agent"] as string | undefined) ?? "agent" };
  if (has(step, "mark")) {
    s.mark(step["mark"] as string, agent);
  } else if (has(step, "note")) {
    s.note(step["note"] as string, agent);
  } else if (has(step, "read")) {
    const result = await s.read(
      step["read"] as string,
      async () => {
        if (has(step, "posted")) return state.ledger.has(step["posted"] as string) ? "yes" : "no";
        return String(step["value"]);
      },
      agent,
    );
    if (has(step, "into")) state.vars.set(step["into"] as string, result);
  } else if (has(step, "write")) {
    await s.write(
      step["write"] as string,
      async () => {
        let committed = false;
        if (step["commit"] === "fresh") {
          const key = step["key"] as string;
          committed = !state.ledger.has(key);
          state.ledger.add(key);
        }
        return new Receipt(true, committed);
      },
      agent,
    );
  } else if (has(step, "call")) {
    await s.call(step["call"] as string, async () => null, agent);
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
  } else {
    throw new Error(`Unknown step ${JSON.stringify(step)}`);
  }
}
