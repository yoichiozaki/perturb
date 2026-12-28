import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { ValidationError, readDocument } from "../src/index.js";

/** The repository root: this module runs from typescript/dist/test. */
export const ROOT = resolve(fileURLToPath(import.meta.url), "../../../..");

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
