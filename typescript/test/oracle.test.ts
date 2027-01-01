/**
 * The TypeScript SDK against the reference interpreter (#32).
 *
 * conformance/oracle.json holds the record that conformance/oracle.py computes
 * for each script and definition. The SDK must write exactly that record, its
 * reader must accept it, and its reader must refuse every mutant record the
 * oracle marks as a forgery.
 */

import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import { Experiment, V3, run } from "../src/index.js";
import { scenario, type Script } from "./script.js";
import { ROOT, accepted } from "./support.js";

type Json = { [key: string]: unknown };
type Compact = unknown[];
interface Row {
  trial: number;
  arm: string;
  outcome: string;
  issues: string[];
  metrics: Json;
  events: Compact[];
  facts?: Compact[];
  decisions?: Compact[];
}
interface Record_ {
  verdict: string;
  assurance?: Compact;
  results: Row[];
}
interface Case {
  name: string;
  script: string;
  definition: Json;
  expected: Record_;
  forgeries: { [rule: string]: Record_ };
}

// generate.py --sweep points the tests at more sampled cases.
const VECTORS = process.env["PERTURB_ORACLE"] ?? join(ROOT, "conformance", "oracle.json");
const CASES = (JSON.parse(readFileSync(VECTORS, "utf8")) as { cases: Case[] }).cases;
const SCRIPTS = new Map<string, Script>(
  readdirSync(join(ROOT, "conformance", "scripts"))
    .filter((name) => name.endsWith(".json"))
    .sort()
    .map((name) => {
      const script = JSON.parse(readFileSync(join(ROOT, "conformance", "scripts", name), "utf8")) as Script;
      return [script.name, script];
    }),
);

test("script rejects invalid steps before running", () => {
  for (const step of [
    { unknown: "x" },
    { mark: "x", extra: true },
    { mark: "x", note: "y" },
    { read: "x", value: "a", posted: "b" },
    { write: "x", key: "k", commit: "maybe" },
    { write: "x", key: "k", commit: "fresh", again: { key: "x" } },
    { write: "x", key: "k", commit: "fresh", again: { key: "x", commit: "fresh", extra: true } },
    { settle: false },
    { settle: 1 },
    { wait: -1 },
    { expose: "unknown" },
    { if: "x", is: "y", then: [], else: [{ count: "x", extra: 1 }] },
    { try: [], catch: [{ unknown: "x" }] },
    { gather: [[{ call: "x", extra: 1 }]] },
    { observe: "x", color: 1 },
    { observe: 1 },
    { observe: "x", subject: "1" },
    { observe: "x", subject: true },
    { observe: "x", complete: 1 },
    { observe: "x", times: 0 },
    { observe: "x", states: "subject" },
    { gather: [[{ observe: "x" }]] },
    { call: "x", inside: [{ mark: "y" }] },
    { call: "x", inside: [{ observe: "y", extra: 1 }] },
    { read: "x", value: "a", inside: [{ join: "y" }] },
    { read: "x", value: "a", unchanged: true, inside: [] },
    { spawn: "x" },
    { spawn: "x", steps: [{ call: "y" }] },
    { attempt: 1 },
    { attempt: "x", agent: "y" },
    { omit: ["x"] },
    { read: "x", value: "a", inside: [{ attempt: "y" }] },
    { call: "x", inside: [{ omit: "y" }] },
  ]) {
    assert.throws(() => scenario({ name: "test", operations: {}, steps: [step], metrics: {} }));
  }
  assert.throws(() =>
    scenario({ name: "test", operations: {}, steps: [], metrics: {}, extra: true } as Script),
  );
  assert.throws(() =>
    scenario({
      name: "test",
      operations: {},
      steps: [],
      metrics: {},
      handlers: { outage: { effect: "continue" } },
    }),
  );
});

async function record(definition: Json, name: string): Promise<Json> {
  const script = SCRIPTS.get(name) as Script;
  const interventions = new Map();
  const result = await run(
    Experiment.parse(definition, { custom: new Set(Object.keys(script.handlers ?? {})) }),
    scenario(script, interventions),
    {
    target: name,
    operations: script.operations,
    interventions,
    },
  );
  return JSON.parse(JSON.stringify(result.document())) as Json;
}

const FACT = ["role", "subject", "value", "revision", "actor", "unit", "source", "complete", "anchor", "call"];
const DECISION = ["passed", "reason", "fact", "reference"];
const ASSURANCE = ["bound", "confidence", "evaluated", "failed", "required", "verdict", "reason"];

/** A row's facts or decisions as the values of their fields, null for the passed that an unknown decision omits. */
function values(items: unknown, keys: readonly string[]): Compact[] {
  return (items as Json[]).map((item) => keys.map((key) => item[key] ?? null));
}

function objects(items: readonly Compact[], keys: readonly string[]): Json[] {
  return items.map((item) =>
    Object.fromEntries(keys.map((key, index) => [key, item[index]]).filter(([, value]) => value !== null)),
  );
}

function compact(document: Json): Record_ {
  const rows = (document["results"] as Json[]).map((row) => {
    const events = (row["events"] as Json[]).map((e) => {
      const item: unknown[] = [e["kind"], e["name"], e["agent"], e["rule"]];
      if ("call" in e) item.push(e["call"]);
      if ("stop" in e) item.push(e["stop"], e["exposure"]);
      if ("time" in e) item.push(["time", e["time"]]);
      if (e["gather"]) item.push("gather");
      return item;
    });
    return {
      trial: row["trial"] as number,
      arm: row["arm"] as string,
      outcome: row["outcome"] as string,
      issues: row["issues"] as string[],
      metrics: row["metrics"] as Json,
      events,
      ...("facts" in row ? { facts: values(row["facts"], FACT) } : {}),
      ...("decisions" in row ? { decisions: values(row["decisions"], DECISION) } : {}),
    };
  });
  const stated = document["assurance"] as Json | undefined;
  return {
    verdict: document["verdict"] as string,
    ...(stated === undefined ? {} : { assurance: ASSURANCE.map((key) => stated[key]) }),
    results: rows,
  };
}

function expand(document: Json, forged: Record_): Json {
  const v3 = document["apiVersion"] === V3;
  const rows = forged.results.map((row) => {
    const events = row.events.map((item, index) => {
      const [kind, name, agent, rule, ...rest] = item;
      const event: Json = { seq: index + 1, kind, name, agent, rule };
      if (rest.length > 0 && rest[rest.length - 1] === "gather") {
        rest.pop();
        event["gather"] = true;
      }
      if (rest.length > 0 && Array.isArray(rest[rest.length - 1]) && (rest[rest.length - 1] as unknown[])[0] === "time") {
        event["time"] = (rest.pop() as unknown[])[1];
      }
      if (v3 && (kind === "inject" || kind === "commit" || kind === "unknown" || kind === "complete")) {
        event["call"] = rest[0];
        if (kind === "inject") {
          event["stop"] = rest[1];
          event["exposure"] = rest[2];
        }
      }
      return event;
    });
    return {
      ...row,
      events,
      ...(row.facts !== undefined ? { facts: objects(row.facts, FACT) } : {}),
      ...(row.decisions !== undefined ? { decisions: objects(row.decisions, DECISION) } : {}),
    };
  });
  const { assurance: _, ...rest } = document;
  const stated = forged.assurance;
  return {
    ...rest,
    verdict: forged.verdict,
    ...(stated === undefined
      ? {}
      : { assurance: Object.fromEntries(ASSURANCE.map((key, index) => [key, stated[index]])) }),
    results: rows,
  };
}

describe("the SDK writes the record the oracle computes", () => {
  for (const c of CASES) {
    test(c.name, async () => {
      const document = await record(c.definition, c.script);
      assert.deepStrictEqual(compact(document), c.expected);
      assert.ok(accepted(document));
    });
  }
});

describe("the reader refuses a record that breaks a rule", () => {
  for (const c of CASES) {
    for (const rule of Object.keys(c.forgeries)) {
      test(`${c.name}:${rule}`, async () => {
        const document = await record(c.definition, c.script);
        assert.ok(accepted(document));
        const forgery = c.forgeries[rule] as Record_;
        const forged = expand(document, forgery);
        assert.deepStrictEqual(compact(forged), forgery);
        assert.ok(!accepted(forged), `the reader accepted a record that breaks ${rule}`);
      });
    }
  }
});

test("the refund scripts reproduce the golden trace", async () => {
  const golden = JSON.parse(readFileSync(join(ROOT, "conformance", "refund.golden.json"), "utf8")) as {
    [variant: string]: string[][];
  };
  const definition = JSON.parse(readFileSync(join(ROOT, "experiments", "refund.json"), "utf8")) as Json;
  for (const variant of ["broken", "fixed"]) {
    const document = await record({ ...definition, target: `refund-${variant}` }, `refund-${variant}`);
    const treatments = (document["results"] as Json[]).filter((r) => r["arm"] === "treatment");
    assert.equal(treatments.length, definition["trials"]);
    for (const row of treatments) {
      assert.deepStrictEqual(
        (row["events"] as Json[]).map((e) => [e["kind"], e["name"]]),
        golden[variant],
      );
    }
    assert.equal(document["verdict"], variant === "broken" ? "violation" : "passed");
  }
});
