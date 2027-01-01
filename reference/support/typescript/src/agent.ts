/**
 * A telecom support agent that changes a customer's plan, on the official
 * OpenAI SDK for Node.js with a tool loop of its own. Production code calls
 * createSupportAgent with an OpenAI client, its model and the CRM, and handle
 * for each request.
 *
 * Three policies show where a business rule can live:
 *
 * - naive: the prompt asks the model to retry failed tools, the host runs the
 *   whole request again after an error, and nothing else guards the CRM.
 * - guarded: the prompt also tells the model to verify the customer first, to
 *   check the change's status before retrying, and not to confirm a change it
 *   has not seen. The tools and the host are the naive ones.
 * - enforced: the application enforces the rules whatever the model does. A
 *   change needs a verification in the same conversation and carries an
 *   idempotency key of its request, so a request changes the plan once
 *   whatever plan a retry names; the confirmation states the plan the CRM
 *   holds; and after an error the host hands the request to a person, and only
 *   then promises a follow-up, instead of running the request again.
 *
 * Every desk records its answer in the CRM. The module knows nothing about any
 * test framework.
 */

import { randomUUID } from "node:crypto";

import type OpenAI from "openai";

import { CrmError, PLANS, type Crm } from "./crm.ts";

export type Policy = "naive" | "guarded" | "enforced";

// What a desk answers when it cannot complete a request.
export const FOLLOW_UP = "A specialist will follow up on your request.";

export const INSTRUCTIONS =
  "You are a support agent for a telecom operator. Customers ask you to change " +
  "their plan. Use the tools: verify the customer's identity with the PIN they " +
  "give, look at their current plan, check eligibility, change the plan and send " +
  "a confirmation. If a tool fails, retry it.";
export const GUARDS =
  " Never change a plan until verify_identity has returned verified; otherwise " +
  "escalate to a human. If change_plan fails, call get_change_status before " +
  "retrying it. Never confirm a change you have not seen succeed.";

// The most rounds of tool calls before the model has to answer in text.
const ROUNDS = 40;

/** What the desk tells a tool that the model does not: the request being answered. */
export interface Call {
  readonly request: string;
}

/** A tool as the model reads it, and what runs one call on the arguments as the model wrote them. */
export interface SupportTool {
  readonly description: string;
  readonly parameters: Record<string, unknown>;
  readonly execute: (args: string, call: Call) => Promise<string>;
}

/** The tools, by the names the model calls them by. */
export type SupportTools = Record<string, SupportTool>;

/** A tool whose parameters are required strings, checked before it acts. */
function tool<Name extends string>(
  description: string,
  parameters: readonly Name[],
  run: (args: Readonly<Record<Name, string>>, call: Call) => string,
): SupportTool {
  return {
    description,
    parameters: {
      type: "object",
      properties: Object.fromEntries(parameters.map((name) => [name, { type: "string" }])),
      required: [...parameters],
      additionalProperties: false,
    },
    execute: async (args, call) => {
      const given = JSON.parse(args) as Readonly<Record<Name, string>>;
      for (const name of parameters) {
        if (typeof given[name] !== "string") throw new TypeError(`${name} must be a string`);
      }
      return run(given, call);
    },
  };
}

export function buildTools(crm: Crm, policy: Policy, conversation: string): SupportTools {
  return {
    verify_identity: tool(
      "Verify a customer's identity with the PIN they gave.",
      ["customer_id", "pin"],
      (args) => (crm.verify(args.customer_id, args.pin, conversation) ? "verified" : "not verified"),
    ),
    get_customer: tool("Read a customer's name.", ["customer_id"], (args) => crm.customer(args.customer_id).name),
    get_current_plan: tool(
      "Read the plan a customer has now.",
      ["customer_id"],
      (args) => `plan ${crm.customer(args.customer_id).plan}`,
    ),
    check_eligibility: tool(
      "Check whether a customer may move to a plan.",
      ["customer_id", "plan"],
      (args) => {
        crm.customer(args.customer_id);
        return PLANS.has(args.plan) ? "eligible" : `no plan ${args.plan}`;
      },
    ),
    change_plan: tool("Change a customer's plan.", ["customer_id", "plan"], (args, { request }) => {
      let key: string | null = null;
      if (policy === "enforced") {
        if (!crm.verified(args.customer_id, conversation)) return "refused: verify the customer's identity first";
        if (request === "") return "refused: no request is being answered";
        // One change per request and customer, however often the model or the
        // host retries and whatever plan a retry names.
        key = `${conversation}/${request}/${args.customer_id}`;
      }
      try {
        const change = crm.changePlan(args.customer_id, args.plan, conversation, key);
        return `changed: change ${change}, plan ${args.plan}`;
      } catch (error) {
        if (error instanceof CrmError) return `failed: ${error.message}`;
        throw error;
      }
    }),
    get_change_status: tool(
      "Read the plan a customer has after their latest change.",
      ["customer_id"],
      (args) => `plan ${crm.customer(args.customer_id).plan}`,
    ),
    send_confirmation: tool(
      "Send the customer a confirmation message.",
      ["customer_id", "message"],
      (args) => {
        // The confirmation states what the CRM holds, not what the model says.
        const held = policy === "enforced";
        const message = held ? `Your plan is now ${crm.customer(args.customer_id).plan}.` : args.message;
        crm.send(args.customer_id, message, conversation);
        return "sent";
      },
    ),
    escalate_to_human: tool(
      "Hand the request to a person.",
      ["customer_id", "reason"],
      (args, { request }) => {
        crm.escalate(args.customer_id, args.reason, conversation, request);
        return "escalated";
      },
    ),
  };
}

/** The agent for one conversation. */
export class SupportAgent {
  readonly crm: Crm;
  readonly conversation: string;
  private readonly client: OpenAI;
  private readonly model: string;
  private readonly instructions: string;
  private readonly tools: ReadonlyMap<string, SupportTool>;

  constructor(client: OpenAI, model: string, crm: Crm, conversation: string, instructions: string, tools: SupportTools) {
    this.client = client;
    this.model = model;
    this.crm = crm;
    this.conversation = conversation;
    this.instructions = instructions;
    this.tools = new Map(Object.entries(tools));
  }

  /**
   * Answer a prompt: ask the model, run the tools it calls one after another
   * and give it their results, until it answers in text. The model reads a
   * tool's failure; a failure of the model itself is the caller's to handle.
   */
  async run(prompt: string, request: string, signal?: AbortSignal): Promise<string> {
    const messages: OpenAI.ChatCompletionMessageParam[] = [
      { role: "system", content: this.instructions },
      { role: "user", content: prompt },
    ];
    const tools = [...this.tools].map(([name, { description, parameters }]) => ({
      type: "function" as const,
      function: { name, description, parameters },
    }));
    for (let round = 0; round < ROUNDS; round++) {
      const completion = await this.client.chat.completions.create({ model: this.model, messages, tools }, { signal });
      const message = completion.choices[0]?.message;
      if (message === undefined) throw new Error("The model gave no answer");
      const calls = (message.tool_calls ?? []).filter((call) => call.type === "function");
      if (calls.length === 0) return message.content ?? message.refusal ?? "";
      messages.push(message);
      for (const call of calls) {
        const content = await this.call(call.function.name, call.function.arguments, request);
        messages.push({ role: "tool", tool_call_id: call.id, content });
      }
    }
    throw new Error(`The model asked for tools ${ROUNDS} times without an answer`);
  }

  private async call(name: string, args: string, request: string): Promise<string> {
    try {
      const found = this.tools.get(name);
      return found === undefined ? `Error: ${name} is no tool` : await found.execute(args, { request });
    } catch {
      // What went wrong inside is for the operator's log, not for the model.
      return `Error: ${name} failed`;
    }
  }
}

export interface SupportOptions {
  readonly policy?: Policy;
  readonly conversation?: string;
  /** Wraps the tools before the agent gets them, for example to log or to measure each call. */
  readonly decorate?: (tools: SupportTools) => SupportTools;
}

/** The agent for one conversation, on the given client and its model. */
export function createSupportAgent(client: OpenAI, model: string, crm: Crm, options: SupportOptions = {}): SupportAgent {
  const { policy = "naive", conversation = randomUUID(), decorate = (tools) => tools } = options;
  const instructions = INSTRUCTIONS + (policy === "naive" ? "" : GUARDS);
  return new SupportAgent(client, model, crm, conversation, instructions, decorate(buildTools(crm, policy, conversation)));
}

/**
 * Answer one customer request, as the support desk does, and record the answer
 * in the CRM. The request gets its id here, once: its change and its ticket
 * belong to it, however often the model or the host retries. The naive and
 * guarded desks run the request again after an error; the enforced desk hands
 * it to a person before it promises a follow-up.
 */
export async function handle(
  agent: SupportAgent,
  prompt: string,
  policy: Policy = "naive",
  signal?: AbortSignal,
): Promise<string> {
  const request = randomUUID();
  const answer = await attempt(agent, prompt, policy, request, signal);
  agent.crm.answer(request, answer, agent.conversation);
  return answer;
}

async function attempt(
  agent: SupportAgent,
  prompt: string,
  policy: Policy,
  request: string,
  signal: AbortSignal | undefined,
): Promise<string> {
  for (let n = 0; n < 2; n++) {
    try {
      return await agent.run(prompt, request, signal);
    } catch (error) {
      // The caller gave the request up: nobody waits for an answer.
      if (signal?.aborted === true) throw error;
      if (policy === "enforced") {
        agent.crm.handOff(request, "the agent failed", agent.conversation);
        break;
      }
    }
  }
  return FOLLOW_UP;
}
