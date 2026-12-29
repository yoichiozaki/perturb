/**
 * A host defect that the scenario swallows still decides its arm (R-OUT-7),
 * with the shared cases of conformance/latched.json.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { Experiment, Injected, Receipt, readDocument, run, type Session } from "../src/index.js";
import { ROOT } from "./support.js";

interface Case {
  readonly name: string;
  readonly probe: "read" | "write" | "call" | "mark" | "note";
  readonly agent?: string;
  readonly label?: string;
  readonly ended?: boolean;
  readonly rows: readonly string[];
  readonly verdict: string;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "latched.json"), "utf8")) as {
  readonly definition: { readonly [key: string]: unknown };
  readonly cases: readonly Case[];
};
const PLAN = Experiment.parse(VECTORS.definition);
const operations = { get: "read", look: "read", post: "write", ask: "call" } as const;

const ok = async (): Promise<string> => "ok";

async function probe(s: Session, c: Case): Promise<void> {
  const agent = c.agent ?? "agent";
  switch (c.probe) {
    case "read":
      await s.read("look", ok, { agent });
      break;
    case "write":
      await s.write("post", async () => new Receipt("posted", true), { agent });
      break;
    case "call":
      await s.call("ask", ok, { agent });
      break;
    case "mark":
      s.mark(c.label ?? "probe", { agent });
      break;
    case "note":
      s.note(c.label ?? "probe", { agent });
      break;
  }
}

function scenario(c: Case): (s: Session) => Promise<{ [key: string]: number }> {
  return async (s: Session) => {
    if (c.ended !== true) {
      try {
        await probe(s, c);
      } catch {
        // The scenario swallows whatever the probe raised.
      }
    }
    try {
      await s.read("get", ok);
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      if (c.ended === true) {
        let started!: () => void;
        const ready = new Promise<void>((resolve) => {
          started = resolve;
        });
        void s.spawn(
          () =>
            new Promise<void>((resolve) => {
              // Runs when the arm cancels its managed work, after the session ended.
              s.signal.addEventListener("abort", () => {
                probe(s, c).catch(() => undefined);
                resolve();
              });
              started();
            }),
        );
        await ready;
        throw error;
      }
    }
    return { ok: 1 };
  };
}

for (const c of VECTORS.cases) {
  test(`a swallowed defect decides its arm: ${c.name}`, async () => {
    const result = await run(PLAN, scenario(c), { target: "probe", operations });
    assert.deepStrictEqual(
      result.results.map((r) => r.outcome),
      c.rows,
    );
    assert.equal(result.verdict, c.verdict);
    // The runtime's own reader accepts every record it writes.
    readDocument(JSON.parse(JSON.stringify(result.document())));
  });
}
