/**
 * LLM refund agent under Perturb on LangGraph.js.
 *
 * The TypeScript twin of integrations/langgraph/refund_langgraph.py: a
 * StateGraph whose nodes are LangChain's ChatOpenAI and a ToolNode.
 * `instrumentTools` wraps the tools' functions before `tool` builds the tools,
 * `faultFetch` sits under the chat model, and the scripted model (ADR 0084)
 * answers offline. conformance/adapters.py requires its records to equal the
 * Agent Framework host's. LangSmith tracing is switched off whatever the
 * environment says, so the host sends nothing to LangSmith. LangGraph routes
 * only the tool calls whose arguments parsed; the fixed variant also answers
 * the others with an error, so a malformed call reaches the model instead of
 * ending the run.
 */
import { createRequire } from "node:module";

import { main } from "./refund.js";

interface Call {
  readonly id?: string;
  readonly name?: string;
}
interface Message {
  readonly text: string;
  readonly tool_calls?: readonly Call[];
  readonly invalid_tool_calls?: readonly Call[];
}
interface State {
  readonly messages: readonly Message[];
}
interface Graph {
  addNode(name: string, node: unknown): Graph;
  addEdge(from: string, to: string): Graph;
  addConditionalEdges(from: string, route: (state: State) => string, to: readonly string[]): Graph;
  compile(): { invoke: (input: object, config: object) => Promise<State> };
}

const require = createRequire(import.meta.url);
const { tool } = require("@langchain/core/tools") as { tool: (run: unknown, options: object) => object };
const { AIMessage, HumanMessage, SystemMessage, ToolMessage } = require("@langchain/core/messages") as Record<
  "AIMessage" | "HumanMessage" | "SystemMessage" | "ToolMessage",
  new (content: string | object) => Message
>;
const { END, GraphRecursionError, MessagesAnnotation, START, StateGraph } = require("@langchain/langgraph") as {
  END: string;
  GraphRecursionError: new () => Error;
  MessagesAnnotation: unknown;
  START: string;
  StateGraph: new (state: unknown) => Graph;
};
const { ToolNode } = require("@langchain/langgraph/prebuilt") as { ToolNode: new (tools: readonly object[]) => object };
const { ChatOpenAI } = require("@langchain/openai") as {
  ChatOpenAI: new (options: object) => {
    bindTools: (tools: readonly object[]) => { invoke: (messages: readonly Message[]) => Promise<Message> };
  };
};
// The copy that LangChain loads: an import would give another one, whose errors are no instances of this one's.
const { APIError } = require("openai") as { APIError: abstract new (...args: never[]) => Error };

// LangChain would send every prompt and tool result to LangSmith where one of these is true.
for (const name of ["LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2"]) {
  delete process.env[name];
}

process.exitCode = await main({
  name: "refund_langgraph",
  framework: "@langchain/langgraph",
  client: "@langchain/openai",
  agent: ({ variant, api, instructions, tools, fetch, retries }) => {
    const offered = Object.values(tools).map(({ name, description, parameters, execute }) =>
      tool(execute, { name, description, schema: parameters }),
    );
    const model = new ChatOpenAI({
      model: "scripted",
      apiKey: "offline",
      maxRetries: retries,
      timeout: 60_000,
      useResponsesApi: api === "responses",
      configuration: { baseURL: "https://offline.invalid/v1", fetch },
    }).bindTools(offered);
    const asked = ({ messages }: State): Message | undefined =>
      messages.findLast((message) => message instanceof AIMessage);
    // A call whose arguments did not parse is in invalid_tool_calls, not in
    // tool_calls, so without the fixed variant's answer the run ends there.
    const unparsed = (state: State): readonly Call[] =>
      variant === "fixed" ? (asked(state)?.invalid_tool_calls ?? []) : [];
    const graph = new StateGraph(MessagesAnnotation)
      .addNode("agent", async ({ messages }: State) => ({
        messages: [await model.invoke([new SystemMessage(instructions), ...messages])],
      }))
      // Unlike in Python, a tool's error goes to the model by default.
      .addNode("tools", new ToolNode(offered))
      .addNode("refuse", (state: State) => ({
        messages: unparsed(state).map(
          ({ id, name }) =>
            new ToolMessage({
              content: `Error: the arguments of ${name} are not valid JSON.`,
              tool_call_id: id ?? "",
              status: "error",
            }),
        ),
      }))
      .addEdge(START, "agent")
      .addConditionalEdges(
        "agent",
        (state) => (asked(state)?.tool_calls?.length ? "tools" : unparsed(state).length > 0 ? "refuse" : END),
        ["tools", "refuse", END],
      )
      .addConditionalEdges("tools", (state) => (unparsed(state).length > 0 ? "refuse" : "agent"), ["refuse", "agent"])
      .addEdge("refuse", "agent")
      .compile();
    return async (request) => {
      const { messages } = await graph.invoke({ messages: [new HumanMessage(request)] }, { recursionLimit: 40 });
      return messages.at(-1)?.text ?? "";
    };
  },
  // After its retries LangChain passes on the OpenAI SDK's error, fetch's
  // TypeError for a connection that closed in the answer's body, or a
  // TimeoutError of its own.
  gaveUp: (error) =>
    error instanceof APIError ||
    error instanceof GraphRecursionError ||
    error instanceof TypeError ||
    (error instanceof Error && error.name === "TimeoutError"),
});
