/**
 * Privacy of records, reports and summaries (#68, ADR 0050): the manifest
 * refuses the credential forms of conformance/manifest.json, and the synthetic
 * markers of conformance/markers.json, planted in a tool argument, a reply, an
 * exception and a hypothesis, reach no file, path or summary.
 */

import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  Injected,
  Port,
  Receipt,
  checkManifest,
  explore,
  report,
  reportExploration,
  run,
  type Intervention,
  type Run,
  type Session,
} from "../src/index.js";
import { ROOT } from "./support.js";

type Piece = string | [string, number];
interface Case {
  readonly why: string;
  readonly key: string;
  readonly value: readonly Piece[];
}
const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "manifest.json"), "utf8")) as {
  refused: Case[];
  accepted: Case[];
};
const MARKERS = (
  JSON.parse(readFileSync(join(ROOT, "conformance", "markers.json"), "utf8")) as {
    markers: Record<string, string>;
  }
).markers;

/** A value that the vectors state in pieces: a string, or [string, count]. */
function pieces(parts: readonly Piece[]): string {
  return parts.map((p) => (typeof p === "string" ? p : p[0].repeat(p[1]))).join("");
}

/** Why checkManifest refuses entry, or null when it accepts it. */
function refusal(entry: Record<string, string>): string | null {
  try {
    assert.deepStrictEqual(checkManifest(entry), entry);
  } catch (error) {
    if (error instanceof assert.AssertionError) throw error;
    return error instanceof Error ? error.message : String(error);
  }
  return null;
}

for (const c of VECTORS.refused) {
  test(`the manifest refuses ${c.why}`, () => {
    const value = pieces(c.value);
    const message = refusal({ [c.key]: value });
    if (message === null) assert.fail(`accepted ${c.why}`);
    assert.ok(message.includes("looks like a credential"), message);
    // The message names the key and never the value.
    assert.ok(message.includes(`'${c.key}'`) && !message.includes(value), message);
  });
}

test("the manifest accepts each near miss", () => {
  const refused = VECTORS.accepted.filter((c) => refusal({ [c.key]: pieces(c.value) }) !== null).map((c) => c.why);
  assert.deepEqual(refused, []);
});

const OPERATIONS = { lookup: "read", charge: "write", notify: "call", audit: "call" } as const;

function plan(fault: { [key: string]: unknown }, custom: string[] = []): Experiment {
  return Experiment.parse(
    {
      apiVersion: "perturb.dev/v1",
      name: "markers",
      target: "markers",
      hypothesis: `An order is charged once (${MARKERS["hypothesis"]}).`,
      trials: 1,
      seed: 0,
      faults: [fault],
      checks: [{ kind: "max", metric: "charges", limit: 1 }],
    },
    { custom: new Set(custom) },
  );
}

/** Looks an order up with a private argument, reads a private reply and charges again when a charge seems to fail. */
async function retrying(s: Session): Promise<Record<string, number>> {
  const charges: string[] = [];
  const argument = MARKERS["argument"] as string;
  const reply = await s.read("lookup", async () => `${MARKERS["reply"]} for ${argument}`);
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      await s.write("charge", async () => {
        charges.push(argument);
        return new Receipt(reply, true);
      });
      break;
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
    }
  }
  return { charges: charges.length };
}

/** Ends a faulted call in the host's own exception, or in a thrown string. */
function raising(thrown: (message: string) => unknown) {
  return async (s: Session): Promise<Record<string, number>> => {
    try {
      await s.call("notify", async () => undefined);
    } catch (error) {
      if (error instanceof Injected) throw thrown(`cannot notify: ${MARKERS["exception"]}`);
      throw error;
    }
    return { charges: 0 };
  };
}

/** An adapter that latches the host's exception as a defect. */
async function defective(s: Session): Promise<Record<string, number>> {
  const port = new Port(s);
  try {
    await port.call("audit", async () => undefined);
  } catch (error) {
    if (error instanceof Injected) throw port.defect(new TypeError(MARKERS["exception"]));
    throw error;
  }
  return { charges: 0 };
}

/** A read whose replacement, the host's code, throws its own exception. */
async function replaced(s: Session): Promise<Record<string, number>> {
  await s.read("lookup", async () => MARKERS["reply"] as string, {
    replacement: () => {
      throw new SyntaxError(MARKERS["exception"]);
    },
  });
  return { charges: 0 };
}

const leak: Intervention = async () => {
  throw new RangeError(MARKERS["exception"]);
};

function summary(result: Run): string {
  try {
    result.assertPassed();
  } catch (error) {
    return (error as Error).message;
  }
  throw new assert.AssertionError({ message: `${result.name} passed; the markers need a failure` });
}

/** Each marker in a path, a file or a summary; a finding-N.json keeps the hypothesis by contract. */
function scan(directory: string, summaries: readonly string[]): string[] {
  const found: string[] = [];
  const walk = (folder: string): void => {
    for (const name of readdirSync(folder)) {
      const path = join(folder, name);
      const where = relative(directory, path);
      for (const [marker, text] of Object.entries(MARKERS)) {
        if (where.includes(text)) found.push(`${marker} in the path ${where}`);
      }
      if (statSync(path).isDirectory()) {
        walk(path);
        continue;
      }
      const content = readFileSync(path, "utf8");
      for (const [marker, text] of Object.entries(MARKERS)) {
        const keeps = name.startsWith("finding-") && marker === "hypothesis";
        if (content.includes(text) && !keeps) found.push(`${marker} in ${where}`);
      }
    }
  };
  walk(directory);
  summaries.forEach((text, n) => {
    for (const [marker, value] of Object.entries(MARKERS)) {
      if (text.includes(value)) found.push(`${marker} in summary ${n + 1}`);
    }
  });
  return found;
}

test("no marker reaches a file, a path or a summary", async () => {
  const directory = mkdtempSync(join(tmpdir(), "perturb-markers-"));
  try {
    const summaries: string[] = [];
    const options = { target: "markers", operations: OPERATIONS };
    const retried = await run(plan({ operation: "charge", kind: "response_loss" }), retrying, options);
    report(retried, join(directory, "retried"));
    summaries.push(summary(retried));
    const cases: [string, Experiment, (s: Session) => Promise<Record<string, number>>, string][] = [
      ["raised", plan({ operation: "notify", kind: "fail" }), raising((m) => new Error(m)), "Error"],
      ["thrown", plan({ operation: "notify", kind: "fail" }), raising((m) => m), "string"],
      ["handled", plan({ operation: "lookup", kind: "leak" }, ["leak"]), retrying, "RangeError"],
      ["replaced", plan({ operation: "lookup", kind: "replace", value: "stale" }), replaced, "SyntaxError"],
      ["defect", plan({ operation: "audit", kind: "fail" }), defective, "TypeError"],
    ];
    for (const [name, definition, scenario, type] of cases) {
      const result = await run(definition, scenario, { ...options, interventions: { leak } });
      assert.equal(result.results.at(-1)?.outcome, "Infrastructure Error", name);
      report(result, join(directory, name));
      const text = summary(result);
      // The summary still names the exception's type.
      assert.ok(text.includes(`caused by ${type} (message not shown; read the row's error)`), text);
      summaries.push(text);
    }
    const explored = await explore(plan({ operation: "charge", kind: "response_loss" }), retrying, options);
    assert.ok(explored.findings.length > 0);
    reportExploration(explored, join(directory, "explored"));
    assert.deepEqual(scan(directory, summaries), []);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a summary prints only the messages the core wrote", async () => {
  const definition = plan({ operation: "charge", kind: "fail" });
  const options = { target: "markers", operations: OPERATIONS };
  const unhandled = await run(
    definition,
    async (s) => {
      await s.write("charge", async () => new Receipt(1, true));
      return { charges: 0 };
    },
    options,
  );
  assert.ok(summary(unhandled).includes("caused by Injected: fail"), summary(unhandled));
  const unregistered = await run(
    definition,
    async (s) => {
      try {
        await s.read("unknown", async () => "x");
      } catch {
        // A framework swallows the error; the latched defect still ends the arm.
      }
      return { charges: 0 };
    },
    options,
  );
  assert.match(summary(unregistered), /caused by ValidationError: Operation 'unknown' is not registered/);
  const metric = await run(definition, async () => ({ charges: 2000000 }), options);
  assert.match(summary(metric), /caused by ValidationError: Expected an integer from 0 to 1000000/);
});
