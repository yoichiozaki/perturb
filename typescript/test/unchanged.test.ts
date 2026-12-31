/**
 * A replacement that changed nothing (ADR 0073, #84): the shared vectors in
 * conformance/unchanged.json (python/tests/test_unchanged.py).
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Injected,
  Unchanged,
  ValidationError,
  readDocument,
  run,
  type Scenario,
  type Session,
} from "../src/index.js";
import type { Capability } from "../src/model.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "unchanged.json"), "utf8")) as Json;
const OPERATIONS = VECTORS["operations"] as Record<string, Capability>;

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(changes: Json): Json {
  const document = plain(VECTORS["definition"]);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) delete document[key];
    else document[key] = plain({ value })["value"];
  }
  return document;
}

/** Apply edits as Python does: a removed list item shifts the rest. */
function edit(document: Json, edits: readonly Json[]): Json {
  for (const change of edits) {
    const path = change["path"] as (string | number)[];
    let node = document as Record<string | number, unknown>;
    for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
    const last = path[path.length - 1] as string | number;
    if (change["remove"]) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: change["value"] })["value"];
    }
  }
  return document;
}

function replacement(label: string): string {
  if (label === "same") throw new Unchanged();
  return label;
}

/**
 * The scripted members of the vectors: read reads status, whose real value is
 * ok, through a replacement that raises Unchanged for the label same; call
 * makes the call; an injected signal is caught.
 */
function host(members: readonly (readonly [string, string][])[]): Scenario {
  return async (s: Session) => {
    let calls = 0;
    let stale = 0;
    const member =
      (index: number, script: readonly [string, string][]) => async (): Promise<void> => {
        const agent = `m${index + 1}`;
        for (const [step, argument] of script) {
          calls += 1;
          try {
            if (step === "read") {
              const value = await s.read(argument, async () => "ok", { agent, replacement });
              if (value !== "ok") stale += 1;
            } else {
              await s.call(argument, async () => "ok", { agent });
            }
          } catch (error) {
            if (!(error instanceof Injected)) throw error;
          }
        }
      };
    await s.gather(...members.map((script, index) => member(index, script)));
    return { calls, stale };
  };
}

const runs = new Map<string, Promise<Json>>();
function vectorRun(name: string): Promise<Json> {
  let found = runs.get(name);
  if (found === undefined) {
    const c = (VECTORS["runs"] as Json[]).find((r) => r["name"] === name) as Json;
    const plan = Experiment.parse(definition(c["changes"] as Json));
    found = run(plan, host(c["members"] as [string, string][][]), {
      target: plan.target,
      operations: OPERATIONS,
    }).then((result) => plain(result.document()));
    runs.set(name, found);
  }
  return found;
}

describe("unchanged.json", () => {
  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const document = await vectorRun(c["name"] as string);
      assert.deepEqual([document["verdict"], document["results"]], [c["verdict"], c["results"]]);
      assert.equal(readDocument(plain(document)).verdict, c["verdict"]);
    });
  }

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = edit(plain(await vectorRun(c["run"] as string)), c["edits"] as Json[]);
      assert.throws(() => readDocument(document), ValidationError, `accepted ${c["name"] as string}`);
    });
  }
});
