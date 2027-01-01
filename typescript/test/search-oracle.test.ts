/** The native search and verify-search reader against R-SEARCH (#94). */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { Experiment, ValidationError, type Intervention, type Session } from "../src/index.js";
import { SEARCH_LIMIT, exploreVerified } from "../src/exploration.js";
import type { JsonObject } from "../src/model.js";
import { readExplorationDocument } from "../src/reader.js";
import { scenario, type Script } from "./script.js";
import { ROOT } from "./support.js";

interface Case {
  name: string;
  script: string;
  second?: string;
  definition: JsonObject;
  options: {
    variant?: string;
    depth?: number;
    budget?: number;
    parallel?: number;
    alone?: string[];
    work?: number;
    limit?: number;
    stop?: number;
    stopPoll?: number;
  };
  resume?: string;
  arms?: number;
  expected: JsonObject;
  forgeries: Record<string, JsonObject>;
}

const vectors = readFileSync(join(ROOT, "conformance", "search-oracle.json"), "utf8");
const cases = (JSON.parse(vectors) as { cases: Case[] }).cases;
const saved = new Map(cases.map((c) => [c.name, c.expected]));
const load = (name: string): Script =>
  JSON.parse(readFileSync(join(ROOT, "conformance", "scripts", `${name}.json`), "utf8")) as Script;
const json = (value: unknown): JsonObject => JSON.parse(JSON.stringify(value)) as JsonObject;

for (const c of cases) {
  test(c.name, async () => {
    const script = load(c.script);
    const second = c.second === undefined ? undefined : load(c.second);
    const { limit, stop, stopPoll, ...options } = c.options;
    const handlers = new Map<string, Intervention>();
    const action = scenario(script, handlers);
    assert.ok(handlers.size === 0 || (options.parallel ?? 1) === 1);
    let recorded = 0;
    let polls = 0;
    let arms = 0;
    const play = (session: Session): Promise<Map<string, number>> => {
      arms += 1;
      if (handlers.size > 0) return action(session);
      return scenario(session.number === 2 && second !== undefined ? second : script)(session);
    };
    const plan = Experiment.parse(c.definition, { custom: new Set(handlers.keys()) });
    const bytes = SEARCH_LIMIT.bytes;
    try {
      SEARCH_LIMIT.bytes = limit ?? bytes;
      const found = await exploreVerified(plan, play, {
        ...options,
        target: plan.target,
        operations: script.operations,
        interventions: handlers,
        manifest: { workload: script.name },
        progress: (n) => { recorded = n; },
        stop: () => recorded === stop || (recorded > 0 && ++polls === stopPoll),
        ...(c.resume === undefined ? {} : { resume: readExplorationDocument(saved.get(c.resume) as JsonObject) }),
      });
      const actual = json(found.document());
      const manifest = actual["manifest"] as JsonObject;
      for (const key of Object.keys(manifest)) if (key.startsWith("perturb.")) delete manifest[key];
      assert.deepStrictEqual(actual, c.expected);
      assert.deepStrictEqual(json(readExplorationDocument(actual).document()), actual);
      if (c.arms !== undefined) assert.equal(arms, c.arms);
    } finally {
      SEARCH_LIMIT.bytes = bytes;
    }
  });

  for (const [rule, forged] of Object.entries(c.forgeries)) {
    test(`${c.name}:${rule}`, () => {
      assert.deepStrictEqual(json(readExplorationDocument(c.expected).document()), c.expected);
      assert.throws(() => readExplorationDocument(forged), ValidationError);
    });
  }
}
