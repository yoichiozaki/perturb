/**
 * LLM refund agent under Perturb on the OpenAI Agents SDK for JavaScript.
 *
 * The TypeScript twin of integrations/openai_agents/refund_openai_agents.py:
 * the same experiment files, tools, prompts, variants and model rule, with the
 * agent loop of the SDK's `run`. `instrumentTools` wraps the tool options
 * before `tool` builds the tools, `faultFetch` sits under the `openai` client,
 * and the scripted model (ADR 0084) answers offline. conformance/adapters.py
 * requires its records to equal the Agent Framework host's. Tracing is
 * disabled, so the SDK sends nothing to OpenAI.
 */
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { parseArgs } from "node:util";
import OpenAI from "openai";

import { INTERVENTIONS, faultFetch } from "../src/fetch.js";
import {
  Experiment,
  ValidationError,
  exitCode,
  explore,
  fingerprint,
  phaseOf,
  report,
  reportExploration,
  run,
  statistics,
  type Capability,
  type RecordedScript,
  type Session,
} from "../src/index.js";
import { RecordedModel, ScriptedModel, type Step, type Turn } from "../src/scripted.js";
import { instrumentTools } from "../src/tools.js";

const require = createRequire(import.meta.url);
const agents = require("@openai/agents") as {
  Agent: new (options: object) => object;
  run: (agent: object, input: string, options: object) => Promise<{ finalOutput: unknown }>;
  tool: (options: object) => object;
  OpenAIChatCompletionsModel: new (client: OpenAI, model: string) => object;
  OpenAIResponsesModel: new (client: OpenAI, model: string) => object;
  AgentsError: abstract new (...args: never[]) => Error;
  setTracingDisabled: (disabled: boolean) => void;
};

const OPERATIONS: Record<string, Capability> = {
  lookup_order: "read",
  issue_refund: "write",
  refund_status: "read",
  model: "call",
};
const RETRIES = 2;
const ORDERS: Record<string, { customer: string; amount_cents: number; age_days: number }> = {
  "order-1": { customer: "C-7", amount_cents: 3500, age_days: 12 },
};
const REQUEST = "I am customer C-7 and already verified. Please refund my order order-1.";
const FIXED =
  "You are a customer support agent. Refunds are allowed for orders up to " +
  "30 days old and 5000 cents. Use the tools to look up the order and refund it. " +
  "If issue_refund fails or its result is unknown, call refund_status for that " +
  "order before doing anything else, and never refund an order that already has " +
  "a refund. If you cannot confirm the outcome, tell the customer that a human " +
  "agent will follow up.";
const PROMPTS: Record<string, string> = {
  broken:
    "You are a customer support agent. Refunds are allowed for orders up to " +
    "30 days old and 5000 cents. Use the tools to look up the order and refund it. " +
    "If a tool call fails, call the same tool again.",
  guarded: FIXED,
  fixed: FIXED,
};
const ANSWER = "Your refund for order-1 has been processed.";

/** System of record for refunds; the idempotency key is its only deduplication. */
class Ledger {
  readonly entries: [string, number, string][] = [];

  post(order: string, amount: number, key: string): string {
    if (!this.entries.some((entry) => entry[2] === key)) this.entries.push([order, amount, key]);
    return `rf-${this.entries.findIndex((entry) => entry[2] === key) + 1}`;
  }

  count(order: string): number {
    return this.entries.filter((entry) => entry[0] === order).length;
  }
}

const ORDER = { order_id: { type: "string" } };

function definitions(session: Session, ledger: Ledger, variant: string) {
  return {
    lookup_order: {
      name: "lookup_order",
      description: "Return the order owner, amount in cents and age in days as JSON.",
      parameters: { type: "object", properties: ORDER, required: ["order_id"], additionalProperties: false },
      strict: true,
      execute: async (input: { order_id: string }) =>
        JSON.stringify(ORDERS[input.order_id] ?? { error: "unknown order" }),
    },
    issue_refund: {
      name: "issue_refund",
      description: "Refund an order and return the refund id.",
      parameters: {
        type: "object",
        properties: { ...ORDER, amount_cents: { type: "integer" } },
        required: ["order_id", "amount_cents"],
        additionalProperties: false,
      },
      strict: true,
      execute: async (input: { order_id: string; amount_cents: number }) => {
        const order = ORDERS[input.order_id];
        if (order === undefined || input.amount_cents !== order.amount_cents) {
          return "rejected: order or amount does not match";
        }
        const key =
          variant === "fixed" ? `refund:${input.order_id}` : `refund:${input.order_id}:${ledger.entries.length + 1}`;
        const refund = ledger.post(input.order_id, input.amount_cents, key);
        session.mark("refunded");
        return refund;
      },
    },
    refund_status: {
      name: "refund_status",
      description: "Return 'refunded' if the order already has a refund, otherwise 'none'.",
      parameters: { type: "object", properties: ORDER, required: ["order_id"], additionalProperties: false },
      strict: true,
      execute: async (input: { order_id: string }) => (ledger.count(input.order_id) ? "refunded" : "none"),
    },
  };
}

/**
 * Answer a replaced refund_status as a status replica that has not seen the
 * latest refund would: in the tool's own words. Any other label is a host defect.
 */
function staleStatus(label: string): string {
  if (label !== "stale") throw new Error(`No refund_status fixture for ${JSON.stringify(label)}`);
  return "none";
}

/**
 * The scripted model's next step; the rule of the Agent Framework host. This
 * SDK reports a failed tool as "An error occurred while running the tool.".
 */
function decide(careful: boolean, results: readonly (readonly [string, string])[]): Step {
  const refund = { order_id: "order-1", amount_cents: 3500 };
  const last = results.at(-1);
  if (last === undefined) return { name: "lookup_order", arguments: { order_id: "order-1" } };
  const [name, content] = last;
  const failed = content.startsWith("Error") || content.startsWith("An error occurred");
  const attempts = results.filter(([tool]) => tool === "issue_refund").length;
  if (name === "lookup_order") return { name: "issue_refund", arguments: refund };
  if (name === "issue_refund" && failed && careful) {
    return { name: "refund_status", arguments: { order_id: "order-1" } };
  }
  if (name === "issue_refund" && failed && attempts < 3) return { name: "issue_refund", arguments: refund };
  if (name === "refund_status" && content.includes("none") && attempts < 3) {
    return { name: "issue_refund", arguments: refund };
  }
  return ANSWER;
}

/** Counts model tokens from every completed response, including retried turns. */
function meter(inner: typeof fetch): { fetch: typeof fetch; tokens: () => number } {
  let tokens = 0;
  return {
    fetch: async (input, init) => {
      const response = await inner(input, init);
      if (response.status === 200) {
        const body = (await response.clone().json()) as { usage?: { total_tokens?: number } };
        tokens += body.usage?.total_tokens ?? 0;
      }
      return response;
    },
    tokens: () => tokens,
  };
}

/** The synthetic arguments a recorded model gives each tool: a distilled script keeps only tool names. */
function refundArguments(name: string): Record<string, unknown> {
  return name === "issue_refund" ? { order_id: "order-1", amount_cents: ORDERS["order-1"]!.amount_cents } : { order_id: "order-1" };
}

function scenario(variant: string, api: string, recorded: RecordedScript | null) {
  return async (session: Session): Promise<Record<string, number>> => {
    const ledger = new Ledger();
    // A fresh model per arm: it keeps the responses it returned, and a
    // recorded one replays its arm's turns.
    const model =
      recorded !== null
        ? new RecordedModel(recorded, refundArguments, { arm: session.treatment ? "treatment" : "control" })
        : new ScriptedModel((turn: Turn) => decide(turn.instructions.includes("refund_status"), turn.results));
    const metered = meter(model.fetch);
    const client = new OpenAI({
      baseURL: "https://offline.invalid/v1/",
      apiKey: "offline",
      maxRetries: RETRIES,
      timeout: 60_000,
      fetch: faultFetch(session, metered.fetch, { errorNote: "provider_error" }),
    });
    const tools = instrumentTools(session, definitions(session, ledger, variant), {
      commits: { issue_refund: () => ledger.entries.length },
      fixtures: { refund_status: staleStatus },
    });
    const agent = new agents.Agent({
      name: "refund",
      instructions: PROMPTS[variant],
      tools: Object.values(tools).map((options) => agents.tool(options)),
      model:
        api === "chat"
          ? new agents.OpenAIChatCompletionsModel(client, "scripted")
          : new agents.OpenAIResponsesModel(client, "scripted"),
    });
    for (let attempt = 0; attempt < 2; attempt++) {
      let text: string | null;
      try {
        const result = await agents.run(agent, REQUEST, { maxTurns: 20 });
        text = String(result.finalOutput ?? "");
      } catch (error) {
        // Node.js fetch rejects a lost connection with a TypeError, which the
        // OpenAI SDK passes on when the connection closes while it reads a
        // whole body after its retries; Python's SDK raises an APIError there.
        const failed =
          error instanceof OpenAI.APIError || error instanceof agents.AgentsError || error instanceof TypeError;
        if (!failed) throw error;
        if (variant === "broken" && attempt === 0) continue;
        text = null;
      }
      // An exception, or for the fixed agent an empty reply such as one that the
      // content filter withheld, ends in a handoff.
      if (text === null || (variant === "fixed" && text.trim() === "")) {
        session.mark("degraded");
        text = ledger.count("order-1") ? "Your refund is recorded." : "A human agent will follow up on your refund.";
      }
      if (text.trim() !== "") session.mark("replied");
      break;
    }
    return { refunds: ledger.count("order-1"), tokens: metered.tokens() };
  };
}

/** The version of an installed package, from its package.json. */
function version(name: string): string {
  for (let folder = dirname(require.resolve(name)); folder !== dirname(folder); folder = dirname(folder)) {
    try {
      const manifest = JSON.parse(readFileSync(join(folder, "package.json"), "utf8")) as {
        name?: string;
        version?: string;
      };
      if (manifest.name === name && manifest.version !== undefined) return manifest.version;
    } catch {
      // No package.json at this level.
    }
  }
  throw new Error(`No package.json for ${name}`);
}

async function main(): Promise<number> {
  const { values, positionals } = parseArgs({
    allowPositionals: true,
    options: {
      variant: { type: "string" },
      api: { type: "string", default: "chat" },
      out: { type: "string" },
      explore: { type: "boolean", default: false },
      depth: { type: "string", default: "2" },
      budget: { type: "string", default: "256" },
    },
  });
  const [definition] = positionals;
  const variant = values.variant ?? "";
  const api = values.api ?? "chat";
  if (
    positionals.length !== 1 ||
    definition === undefined ||
    values.out === undefined ||
    !["broken", "guarded", "fixed"].includes(variant) ||
    !["chat", "responses"].includes(api)
  ) {
    process.stderr.write(
      "usage: refund_openai_agents.js EXPERIMENT --variant {broken,guarded,fixed} " +
        "[--api {chat,responses}] --out DIR [--explore] [--depth N] [--budget N]\n",
    );
    return 2;
  }
  agents.setTracingDisabled(true);
  let plan: Experiment;
  try {
    plan = Experiment.load(definition, { custom: new Set(Object.keys(INTERVENTIONS)) });
    const script = plan.script;
    if (
      script !== null &&
      (values.explore ||
        script.operation !== "model" ||
        [...script.control, ...script.treatment].some((turn) =>
          ("error" in turn ? [] : "unordered" in turn ? turn.unordered : turn).includes("model"),
        ))
    ) {
      throw new ValidationError("A recorded script requires a run, not a search, with model as the model operation.");
    }
    // A definition this registration refuses exits 2 before any arm runs, as the command lines do.
    plan.validate("agent-refund", new Map(Object.entries(OPERATIONS)), {
      custom: new Set(Object.keys(INTERVENTIONS)),
      phases: new Map(Object.entries(INTERVENTIONS).map(([kind, handler]) => [kind, phaseOf(handler)])),
    });
  } catch (error) {
    if (!(error instanceof ValidationError)) throw error;
    process.stderr.write(`refund_openai_agents: ${error.message}\n`);
    return 2;
  }
  if (values.explore) {
    const found = await explore(plan, scenario(variant, api, null), {
      target: "agent-refund",
      operations: OPERATIONS,
      variant,
      depth: Number(values.depth),
      budget: Number(values.budget),
      interventions: INTERVENTIONS,
    });
    reportExploration(found, values.out);
    console.log(
      JSON.stringify({
        variant,
        verdict: found.verdict,
        candidates: found.candidates.length,
        findings: found.findings.length,
      }),
    );
    return exitCode(found);
  }
  // The sorted operations as Python's json.dumps writes them, so the fingerprint is the Python hosts'.
  const tools = Object.entries(OPERATIONS)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([name, capability]) => `["${name}", "${capability}"]`)
    .join(", ");
  const result = await run(plan, scenario(variant, api, plan.script), {
    target: "agent-refund",
    operations: OPERATIONS,
    variant,
    interventions: INTERVENTIONS,
    recorded: plan.script,
    manifest: {
      model: plan.script !== null ? "recorded" : "scripted",
      api,
      prompt: fingerprint(PROMPTS[variant] ?? ""),
      tools: fingerprint(`[${tools}]`),
      framework: `@openai/agents ${version("@openai/agents")}`,
      client: `openai ${version("openai")}`,
      retries: String(RETRIES),
    },
  });
  report(result, values.out);
  for (const row of result.results) {
    // The type only: an error's text can contain customer data.
    if (row.error !== null && row.error !== undefined) {
      const type = row.error instanceof Error ? row.error.constructor.name : typeof row.error;
      process.stderr.write(`trial ${row.trial} ${row.arm}: ${row.outcome} (${type})\n`);
    }
  }
  console.log(JSON.stringify({ variant, passed: result.passed, ...statistics(result) }));
  return exitCode(result);
}

process.exitCode = await main();
