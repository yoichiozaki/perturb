/**
 * The buyer agent of a purchasing department. It delegates a purchase request
 * to the approvals agent over A2A, confirms the request when the approvals
 * agent asks for input, and reads the task's end. Production code calls
 * createBuyer with an A2A client of the approvals agent and a way to open a
 * session with the ledger's MCP server, and Buyer.purchase for each request.
 *
 * The policies differ only after a task that did not complete:
 *
 * - naive reads a canceled, failed or unfinished task as permission to start
 *   a fresh one, once.
 * - verified opens a new session with the ledger and reads the request's
 *   status first: a debited request is done, and a fresh task starts only
 *   when the ledger has no debit. When it cannot read the ledger, it stops and
 *   leaves the request to a person.
 *
 * The module knows nothing about any test framework.
 */

import { Message, TaskState, type Task } from "@a2a-js/sdk";
import type { Client } from "@a2a-js/sdk/client";

import { textOf, type Connect } from "./approvals.ts";
import { DEBITED } from "./ledger.ts";

export type Policy = "naive" | "verified";

// A buyer starts at most this many tasks for one request.
export const TASKS = 2;

/**
 * What the buyer decided, "approved", "failed" or "unknown", and the end of
 * each task it started, as a state name such as "completed", or "error" when
 * the exchange failed.
 */
export class Outcome {
  readonly decision: string;
  readonly ends: readonly string[];

  constructor(decision: string, ends: readonly string[]) {
    this.decision = decision;
    this.ends = ends;
  }
}

// A stopped arm cancels its work; that is not a failed exchange.
function aborted(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

/** A task's state in lower case without its prefix, such as "completed". */
export function ended(task: Task | undefined): string {
  if (task === undefined) return "error";
  const state = TaskState[task.status?.state ?? TaskState.TASK_STATE_UNSPECIFIED];
  return state.replace(/^TASK_STATE_/, "").toLowerCase();
}

/** Delegates each purchase request to the approvals agent. */
export class Buyer {
  readonly agent: Client;
  readonly ledger: Connect;
  readonly policy: Policy;

  constructor(agent: Client, ledger: Connect, policy: Policy) {
    this.agent = agent;
    this.ledger = ledger;
    this.policy = policy;
  }

  async purchase(request: string, amount: number): Promise<Outcome> {
    const ends: string[] = [];
    for (let n = 0; n < TASKS; n++) {
      const end = await this.delegate(request, amount);
      ends.push(end);
      if (end === "completed") return new Outcome("approved", ends);
      if (this.policy === "verified") {
        let debited: boolean;
        try {
          debited = await this.debited(request);
        } catch (error) {
          if (aborted(error)) throw error;
          // Without the ledger, a fresh task could pay twice.
          return new Outcome("unknown", ends);
        }
        if (debited) return new Outcome("approved", ends);
      }
    }
    return new Outcome("failed", ends);
  }

  /** Start a task for the request, confirm it when asked, and return how the task ended. */
  async delegate(request: string, amount: number): Promise<string> {
    try {
      let task = await this.say(`approve ${request} ${amount}`);
      if (ended(task) === "input_required") task = await this.say(`approved ${request}`, task);
      return ended(task);
    } catch (error) {
      if (aborted(error)) throw error;
      return "error";
    }
  }

  async say(text: string, task?: Task): Promise<Task | undefined> {
    const message = Message.fromJSON({
      messageId: crypto.randomUUID(),
      role: "ROLE_USER",
      parts: [{ text }],
      ...(task === undefined ? {} : { taskId: task.id, contextId: task.contextId }),
    });
    const answer = await this.agent.sendMessage({ message } as Parameters<Client["sendMessage"]>[0]);
    return "status" in answer ? answer : undefined;
  }

  /** Whether the ledger has a debit for the request, read in a new session. */
  async debited(request: string): Promise<boolean> {
    const ledger = await this.ledger();
    try {
      return textOf(await ledger.callTool({ name: "status", arguments: { request } })) === DEBITED;
    } finally {
      await ledger.close();
    }
  }
}

export function createBuyer(agent: Client, ledger: Connect, policy: Policy = "naive"): Buyer {
  return new Buyer(agent, ledger, policy);
}
