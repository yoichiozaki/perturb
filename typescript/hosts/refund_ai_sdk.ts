/**
 * LLM refund agent under Perturb on the Vercel AI SDK.
 *
 * The workload of the other reference hosts, with the agent loop of the SDK's
 * `generateText` and its OpenAI provider. `instrumentTools` wraps the tools'
 * `execute`, `faultFetch` is the provider's `fetch`, and the scripted model
 * (ADR 0084) answers offline. conformance/adapters.py requires its records to
 * equal the Agent Framework host's.
 */
import { createRequire } from "node:module";

import { main } from "./refund.js";

const require = createRequire(import.meta.url);
const ai = require("ai") as {
  AISDKError: { isInstance: (error: unknown) => boolean };
  generateText: (options: object) => Promise<{ text: string }>;
  isStepCount: (count: number) => unknown;
  jsonSchema: (schema: object) => unknown;
  tool: (options: object) => object;
};
const { createOpenAI } = require("@ai-sdk/openai") as {
  createOpenAI: (options: object) => Record<"chat" | "responses", (model: string) => unknown>;
};

process.exitCode = await main({
  name: "refund_ai_sdk",
  framework: "ai",
  client: "@ai-sdk/openai",
  agent: ({ api, instructions, tools, fetch, retries }) => {
    const provider = createOpenAI({ baseURL: "https://offline.invalid/v1", apiKey: "offline", fetch });
    const options = {
      model: provider[api]("scripted"),
      instructions,
      tools: Object.fromEntries(
        Object.values(tools).map(({ name, description, parameters, execute }) => [
          name,
          ai.tool({ description, inputSchema: ai.jsonSchema(parameters), execute }),
        ]),
      ),
      stopWhen: ai.isStepCount(20),
      maxRetries: retries,
    };
    return async (prompt) => (await ai.generateText({ ...options, prompt })).text;
  },
  // The SDK reads a request that timed out as aborted: it neither retries it nor
  // wraps fetch's error.
  gaveUp: (error) =>
    ai.AISDKError.isInstance(error) || (error instanceof DOMException && error.name === "TimeoutError"),
});
