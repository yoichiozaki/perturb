import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";

import { V3, ValidationError, readDocument } from "../src/index.js";

/** The repository root: this module runs from typescript/dist/test. */
export const ROOT = resolve(fileURLToPath(import.meta.url), "../../../..");

/** `definition` in `version`, with scripted sampling in perturb.dev/v3 alone: an earlier contract refuses it (ADR 0092). */
export function under(version: string, definition: object): { [key: string]: unknown } {
  const changed: { [key: string]: unknown } = { ...definition, apiVersion: version };
  delete changed["sampling"];
  return version === V3 ? { ...changed, sampling: "scripted" } : changed;
}

/** The names of the fields that a request came with, in lower case. */
export function received(input: string | URL | Request, init: RequestInit | undefined): Set<string> {
  return new Set(new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined)).keys());
}

/**
 * The names of a wire case's header fields that the server received with the
 * case's own request, sorted, or null when the server never received it.
 */
export function receivedFields(item: Record<string, unknown>, heard: Array<[unknown, Set<string>]>): string[] | null {
  const id = (item["request"] as Record<string, unknown>)["id"];
  const held = heard.find(
    ([message]) =>
      typeof message === "object" &&
      message !== null &&
      !Array.isArray(message) &&
      isDeepStrictEqual((message as Record<string, unknown>)["id"], id),
  );
  if (held === undefined) return null;
  const names = new Set(((item["headers"] ?? []) as Array<[string, string]>).map(([name]) => name.toLowerCase()));
  return [...names].filter((name) => held[1].has(name)).sort();
}

/**
 * What fetch rejects with when a server really closes the connection: before it
 * answers, or halfway through the body.
 */
export async function disconnected(when: "before" | "halfway"): Promise<unknown> {
  const server = createServer((request, response) => {
    if (when === "before") {
      request.socket.destroy();
      return;
    }
    response.writeHead(200, { "content-length": "20" });
    response.write("only half", () => response.destroy());
  });
  await new Promise<void>((ready) => server.listen(0, "127.0.0.1", ready));
  try {
    await (await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/`)).text();
    return null;
  } catch (error) {
    return error;
  } finally {
    server.closeAllConnections();
    await new Promise((closed) => server.close(closed));
  }
}

/** What a client reads in the error of a failed request: all but the words of its cause, which say who caused it. */
export function rejection(error: unknown): unknown[] {
  if (!(error instanceof Error)) return [error];
  const cause = error.cause as { name?: unknown; code?: unknown } | undefined;
  return [error instanceof TypeError, error.name, error.message, cause?.name, cause?.code];
}

/** Whether the reader accepts a record; any error but a refusal fails the test. */
export function accepted(document: unknown): boolean {
  try {
    readDocument(document);
  } catch (error) {
    if (error instanceof ValidationError) return false;
    throw error;
  }
  return true;
}
