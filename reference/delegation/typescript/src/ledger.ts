/**
 * The ledger of a purchasing department, its system of record, served over
 * the Model Context Protocol: debit takes a purchase request's amount, and
 * status says whether a request has a debit. Production code serves it over
 * Streamable HTTP; tests serve the same server in their own process.
 *
 * The module knows nothing about agents or about any test framework.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { z } from "zod";

// The answers of status.
export const DEBITED = "debited";
export const NONE = "none";

/**
 * The debits, in the order they were posted: a request and its amount in
 * minor units. Nothing deduplicates them; a request debited twice pays twice.
 */
export class Ledger {
  readonly debits: Array<[string, number]> = [];

  /** Post a debit and return its id. */
  debit(request: string, amount: number): string {
    this.debits.push([request, amount]);
    return `debit-${this.debits.length}`;
  }

  status(request: string): string {
    return this.debits.some(([r]) => r === request) ? DEBITED : NONE;
  }
}

/** An MCP server with the ledger's tools, annotated read-only except the write. */
export function ledgerServer(ledger: Ledger): McpServer {
  const server = new McpServer({ name: "ledger", version: "1.0.0" });
  server.registerTool(
    "debit",
    {
      description: "Debit a purchase request's amount, in minor units, and return the debit's id.",
      inputSchema: { request: z.string(), amount: z.number().int() },
      annotations: { readOnlyHint: false },
    },
    async ({ request, amount }) => ({ content: [{ type: "text", text: ledger.debit(request, amount) }] }),
  );
  server.registerTool(
    "status",
    {
      description: "Return 'debited' if the purchase request has a debit, otherwise 'none'.",
      inputSchema: { request: z.string() },
      annotations: { readOnlyHint: true },
    },
    async ({ request }) => ({ content: [{ type: "text", text: ledger.status(request) }] }),
  );
  return server;
}

/**
 * The ledger's Streamable HTTP endpoint, without sessions: each request gets
 * a server of its own and a JSON answer.
 */
export function ledgerEndpoint(ledger: Ledger): (request: Request) => Promise<Response> {
  return async (request) => {
    const transport = new WebStandardStreamableHTTPServerTransport({ enableJsonResponse: true });
    const server = ledgerServer(ledger);
    await server.connect(transport);
    try {
      return await transport.handleRequest(request);
    } finally {
      await server.close();
    }
  };
}
