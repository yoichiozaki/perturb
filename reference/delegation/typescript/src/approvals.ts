/**
 * The approvals agent of a purchasing department, served over Agent2Agent
 * (A2A). A buyer sends it a purchase request, "approve <request> <amount>"; it
 * asks the buyer to confirm (the task waits for input), and when the buyer
 * answers "approved <request>" in the same task, it debits the ledger through
 * the ledger's MCP server and completes the task with the debit's id.
 *
 * The module knows nothing about any test framework.
 */

import { AgentCard, Message, TaskState, formatSSEEvent, type Task } from "@a2a-js/sdk";
import {
  AgentEvent,
  DefaultRequestHandler,
  InMemoryTaskStore,
  JsonRpcTransportHandler,
  ServerCallContext,
  type AgentExecutor,
  type ExecutionEventBus,
  type RequestContext,
} from "@a2a-js/sdk/server";

/** A session with the ledger's MCP server. */
export interface LedgerSession {
  callTool(params: { name: string; arguments: Record<string, unknown> }): Promise<unknown>;
  close(): Promise<void>;
}

/** Opens a session with the ledger's MCP server. */
export type Connect = () => Promise<LedgerSession>;

/** The text of a tool's first content block. */
export function textOf(result: unknown): string {
  const content = (result as { content?: Array<{ text?: unknown }> }).content;
  const text = content?.[0]?.text;
  if (typeof text !== "string") throw new Error("The tool answered no text");
  return text;
}

/** Asks for the buyer's confirmation of each request, then debits it. */
export class Approvals implements AgentExecutor {
  // Each waiting task's request and amount.
  private readonly asked = new Map<string, [string, number]>();
  private readonly connect: Connect;

  constructor(connect: Connect) {
    this.connect = connect;
  }

  async execute(context: RequestContext, bus: ExecutionEventBus): Promise<void> {
    const { taskId, contextId } = context;
    const message = context.userMessage;
    const part = message.parts[0]?.content;
    const text = (part?.$case === "text" ? part.value : "").split(/\s+/).filter((w) => w !== "");
    const status = (state: TaskState, said?: string): void => {
      const reply =
        said === undefined
          ? undefined
          : Message.fromJSON({ messageId: `${taskId}-${state}`, contextId, taskId, role: "ROLE_AGENT", parts: [{ text: said }] });
      bus.publish(AgentEvent.statusUpdate({ taskId, contextId, status: { state, message: reply, timestamp: undefined }, metadata: undefined }));
    };
    const known: Task | undefined = context.task;
    // Every turn starts with the task.
    bus.publish(
      AgentEvent.task(
        known ?? {
          id: taskId,
          contextId,
          status: { state: TaskState.TASK_STATE_SUBMITTED, message: undefined, timestamp: undefined },
          artifacts: [],
          history: [message],
          metadata: undefined,
        },
      ),
    );
    if (known === undefined) {
      const [verb, request, amount] = text;
      if (text.length !== 3 || verb !== "approve" || request === undefined || amount === undefined || !/^[0-9]+$/.test(amount)) {
        status(TaskState.TASK_STATE_FAILED, "rejected: send approve <request> <amount>");
        bus.finished();
        return;
      }
      this.asked.set(taskId, [request, Number(amount)]);
      status(TaskState.TASK_STATE_INPUT_REQUIRED, `confirm ${request}`);
      bus.finished();
      return;
    }
    const asked = this.asked.get(taskId);
    if (asked === undefined) throw new Error(`No request waits in task ${taskId}`);
    const [request, amount] = asked;
    if (text.length !== 2 || text[0] !== "approved" || text[1] !== request) {
      status(TaskState.TASK_STATE_INPUT_REQUIRED, `confirm ${request}`);
      bus.finished();
      return;
    }
    this.asked.delete(taskId);
    const ledger = await this.connect();
    let debit: string;
    try {
      debit = textOf(await ledger.callTool({ name: "debit", arguments: { request, amount } }));
    } finally {
      await ledger.close();
    }
    bus.publish(
      AgentEvent.artifactUpdate({
        taskId,
        contextId,
        artifact: {
          artifactId: `${taskId}-debit`,
          name: "",
          description: "",
          parts: [{ content: { $case: "text", value: debit }, metadata: undefined, filename: "", mediaType: "" }],
          metadata: undefined,
          extensions: [],
        },
        append: false,
        lastChunk: true,
        metadata: undefined,
      }),
    );
    status(TaskState.TASK_STATE_COMPLETED);
    bus.finished();
  }

  async cancelTask(): Promise<void> {
    throw new Error("An approval cannot be canceled");
  }
}

/** The approvals agent's card, with its JSON-RPC endpoint at url. */
export function card(url: string): AgentCard {
  return AgentCard.fromJSON({
    name: "approvals",
    description: "Approves a purchase request once the buyer confirms it, and debits it.",
    version: "1.0.0",
    supportedInterfaces: [{ url, protocolBinding: "JSONRPC", protocolVersion: "1.0" }],
    capabilities: { streaming: false },
    defaultInputModes: ["text/plain"],
    defaultOutputModes: ["text/plain"],
    skills: [{ id: "approve", name: "approve", description: "Approve and debit a purchase request.", tags: ["purchasing"] }],
  });
}

/**
 * The approvals agent's JSON-RPC endpoint: a JSON answer, or a stream as
 * server-sent events.
 */
export function approvalsEndpoint(connect: Connect, url: string): (request: Request) => Promise<Response> {
  const handler = new JsonRpcTransportHandler(new DefaultRequestHandler(card(url), new InMemoryTaskStore(), new Approvals(connect)));
  return async (request) => {
    const body = (await request.json()) as Record<string, unknown>;
    const answer = await handler.handle(body, new ServerCallContext());
    if (!(Symbol.asyncIterator in answer)) return Response.json(answer);
    let text = "";
    for await (const event of answer) text += formatSSEEvent(event);
    return new Response(text, { status: 200, headers: { "content-type": "text/event-stream" } });
  };
}
