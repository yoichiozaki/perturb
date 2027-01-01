/**
 * The shared definition vectors that need no built-in target: the assurance
 * function, phase conflicts, sampling declarations and metric relations.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import { assurance, type Verdict } from "../src/engine.js";
import {
  Check,
  Experiment,
  V3,
  VERSION,
  ValidationError,
  phaseOf,
  phased,
  run,
  type Capability,
  type Intervention,
  type Phase,
} from "../src/index.js";
import { ROOT, under } from "./support.js";

type Json = { [key: string]: unknown };

function load(name: string): unknown {
  return JSON.parse(readFileSync(join(ROOT, "conformance", name), "utf8"));
}

function refusal(action: () => unknown): string {
  try {
    action();
  } catch (error) {
    if (error instanceof ValidationError) return error.message;
    throw error;
  }
  assert.fail("not refused");
}

describe("assurance.json", () => {
  const cases = load("assurance.json") as Json[];
  for (const c of cases) {
    test(String(c["name"]), () => {
      const got = assurance(
        c["bound"] as number | null,
        c["confidence"] as number | null,
        c["planned"] as number,
        c["evaluated"] as number,
        c["failed"] as number,
        c["distinct"] as number | null,
        c["pool_verdict"] as Verdict,
        (c["repeated"] as boolean | undefined) ?? false,
      );
      assert.deepEqual(got, {
        bound: c["bound"],
        confidence: c["confidence"],
        evaluated: c["evaluated"],
        failed: c["failed"],
        required: c["required"],
        verdict: c["verdict"],
        reason: c["reason"],
      });
    });
  }
});

describe("phases.json", () => {
  const vectors = load("phases.json") as Json;
  const operations = vectors["operations"] as Record<string, Capability>;
  const kinds = vectors["phases"] as Record<string, Phase>;
  const proceed: Intervention = async () => "continue";
  const handlers = new Map(Object.entries(kinds).map(([kind, phase]) => [kind, phased(phase, proceed)]));
  const custom = new Set(handlers.keys());

  function plan(faults: unknown[], version = V3): Experiment {
    return Experiment.parse(
      under(version, {
        name: "phases",
        target: "phases",
        hypothesis: "Every rule's effect reaches the agent.",
        trials: 1,
        seed: 0,
        max_calls: vectors["max_calls"],
        faults,
        checks: [{ kind: "max", metric: "done", limit: 1 }],
      }),
      { custom },
    );
  }

  for (const c of vectors["cases"] as Json[]) {
    test(String(c["name"]), async () => {
      const faults = c["faults"] as Json[];
      let started = 0;
      const scenario = () => {
        started += 1;
        return { done: 1 };
      };
      const execute = (version: string) =>
        run(plan(faults, version), scenario, { target: "phases", operations, interventions: handlers });
      const refused = c["refused"] as { rules: [number, number]; phase: string } | null;
      if (refused === null) {
        await execute(V3);
        assert.equal(started, 2);
      } else {
        const [i, j] = refused.rules;
        const first = faults[i - 1] as Json;
        const second = faults[j - 1] as Json;
        const message =
          `Faults ${i} (${String(first["kind"])}) and ${j} (${String(second["kind"])}) ` +
          `can act in the ${refused.phase} phase of one call of ` +
          `'${String(first["operation"])}', where only one effect can`;
        await assert.rejects(execute(V3), (error: unknown) => {
          assert.ok(error instanceof ValidationError);
          assert.ok(error.message.startsWith(message), error.message);
          return true;
        });
        assert.equal(started, 0);
      }
      // Negative control: v1 keeps the last effect and accepts every case.
      started = 0;
      await execute(VERSION);
      assert.equal(started, 2);
    });
  }

  test("a phase travels with its handler", () => {
    const merged = new Map([...handlers, ["plain", proceed]]);
    assert.deepEqual(
      Object.fromEntries([...merged].map(([kind, handler]) => [kind, phaseOf(handler)])),
      { ...kinds, plain: "admit" },
    );
    // Without the declaration both rules are admit effects, so nothing is refused.
    const both = plan([
      { operation: "model", kind: "cut" },
      { operation: "model", kind: "cut" },
    ]);
    const registered = new Map(Object.entries(operations));
    both.validate("phases", registered, { custom });
    assert.throws(() => phased("acknowledge" as Phase, proceed), /acknowledge belongs to response_loss/);
    assert.match(
      refusal(() => both.validate("phases", registered, { custom, phases: new Map([["replace", "dispatch"]]) })),
      /has a phase but is not a custom kind/,
    );
    assert.match(
      refusal(() =>
        both.validate("phases", registered, { custom, phases: new Map([["cut", "acknowledge" as Phase]]) }),
      ),
      /must act in admit, dispatch or response/,
    );
  });
});

describe("sampling.json definitions", () => {
  const vectors = load("sampling.json") as Json;
  const base = JSON.parse(readFileSync(join(ROOT, String(vectors["base"])), "utf8")) as Json;
  const fields = ["sampling", "tolerance", "confidence"];

  function definition(changes: Json): Json {
    const value: Json = structuredClone(base);
    for (const [key, change] of Object.entries(changes)) {
      if (change === null) delete value[key];
      else value[key] = change;
    }
    return value;
  }

  for (const c of vectors["definitions"] as Json[]) {
    test(String(c["name"]), () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      const canonical = plan.definition();
      const keys = Object.keys(canonical);
      const declared = keys.filter((k) => fields.includes(k));
      // The declaration closes the canonical definition, in a fixed order.
      assert.deepEqual(declared, Object.keys(c["canonical"] as Json));
      assert.deepEqual(declared, keys.slice(keys.length - declared.length));
      assert.deepEqual(Object.fromEntries(declared.map((k) => [k, canonical[k]])), c["canonical"]);
      assert.deepEqual(Experiment.parse(canonical).definition(), canonical);
    });
  }

  for (const c of vectors["invalid"] as Json[]) {
    test(`refuses ${String(c["name"])}`, () => {
      const refused = refusal(() => Experiment.parse(definition(c["changes"] as Json)));
      assert.equal(refused, c["error"] ?? refused);
    });
  }
});

describe("relations.json invalid checks", () => {
  const vectors = load("relations.json") as Json;
  const definition = {
    apiVersion: VERSION,
    name: "relations",
    target: "relations",
    hypothesis: "A delivered claim agrees with its source.",
    trials: 1,
    seed: 0,
    faults: [{ kind: "fail", operation: "search" }],
    checks: [{ kind: "agrees", metric: "claim", reference: "source" }],
  };

  test("the base definition is valid", () => {
    Experiment.parse(definition);
  });

  for (const check of vectors["invalid"] as Json[]) {
    test(`refuses ${JSON.stringify(check)}`, () => {
      refusal(() => Experiment.parse({ ...definition, checks: [check] }));
    });
  }

  test("a metric is not its own reference", () => {
    for (const kind of ["agrees", "changed"]) {
      assert.match(refusal(() => Check.parse({ kind, metric: "x", reference: "x" })), /own reference/);
    }
  });
});
