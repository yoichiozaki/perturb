import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";

import { ValidationError, readDocument } from "../src/index.js";

/** The repository root: this module runs from typescript/dist/test. */
export const ROOT = resolve(fileURLToPath(import.meta.url), "../../../..");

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
