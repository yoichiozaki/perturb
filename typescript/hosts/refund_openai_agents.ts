/**
 * LLM refund agent under Perturb on the OpenAI Agents SDK for JavaScript.
 *
 * The TypeScript twin of integrations/openai_agents/refund_openai_agents.py,
 * with the agent loop of the SDK's `run`. `instrumentTools` wraps the tool
 * options before `tool` builds the tools, `faultFetch` sits under the `openai`
 * client, and the scripted model (ADR 0084) answers offline.
 * conformance/adapters.py requires its records to equal the Agent Framework
 * host's. Tracing is disabled, so the SDK sends nothing to OpenAI.
 */
import { createRequire } from "node:module";
import OpenAI from "openai";

import { main } from "./refund.js";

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
agents.setTracingDisabled(true);

process.exitCode = await main({
  name: "refund_openai_agents",
  framework: "@openai/agents",
  client: "openai",
  agent: ({ api, instructions, tools, fetch, retries }) => {
    const client = new OpenAI({
      baseURL: "https://offline.invalid/v1/",
      apiKey: "offline",
      maxRetries: retries,
      timeout: 60_000,
      fetch,
    });
    const agent = new agents.Agent({
      name: "refund",
      instructions,
      tools: Object.values(tools).map((options) => agents.tool(options)),
      model:
        api === "chat"
          ? new agents.OpenAIChatCompletionsModel(client, "scripted")
          : new agents.OpenAIResponsesModel(client, "scripted"),
    });
    return async (request) => String((await agents.run(agent, request, { maxTurns: 20 })).finalOutput ?? "");
  },
  // Node.js fetch rejects a lost connection with a TypeError, which the OpenAI
  // SDK passes on when the connection closes while it reads a whole body after
  // its retries; Python's SDK raises an APIError there.
  gaveUp: (error) =>
    error instanceof OpenAI.APIError || error instanceof agents.AgentsError || error instanceof TypeError,
});
