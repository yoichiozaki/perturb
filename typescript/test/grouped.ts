/**
 * The parallel tool calls of an attached agent run as a gather (ADR 0067, #89),
 * as the parallel harness tests of integrations/agents/test_adapters.py and
 * ParallelHarnessTests.cs show for the other two languages. Each framework's
 * searches run in a test file of their own, so that no file nears the suite's
 * 60 s limit on a busy runner.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import type { Search } from "../src/index.js";
import { type Api, type Loop, OVERSOLD, PROMPT, made, stock } from "./stock.js";

const RACE = `${OVERSOLD}, after a fault on release`;

export function controlOf(found: Search): readonly (readonly [string, boolean])[] {
  return made(found.exploration?.baseline.find((row) => row.arm === "control"));
}

/** The faults a search tried, or those of the candidates with a verdict, each as its kind and operation. */
export function tried(found: Search, verdict?: string): ReadonlySet<string> {
  const candidates = found.exploration?.candidates.filter((c) => verdict === undefined || c.verdict === verdict) ?? [];
  return new Set(candidates.flatMap((c) => c.faults.map((fault) => `${fault.kind} ${fault.operation}`)));
}

export function triggers(found: Search): readonly string[] {
  return found.groups.find(({ title }) => title === RACE)?.findings.map(({ trigger }) => trigger) ?? [];
}

/** A search reorders the calls of one answer of each model API, streamed or not, on one framework. */
export function reorders(name: string, sdk: (api: Api, stream: boolean) => Loop): void {
  for (const api of ["chat", "responses"] as const) {
    for (const stream of [false, true]) {
      const answer = `${stream ? "streamed " : ""}${api} answer`;
      test(`a search reorders the calls of one ${answer} on ${name}`, async () => {
        const found = await stock(sdk(api, stream), { api }).explore(PROMPT);
        assert.equal(found.verdict, "violation");
        assert.deepEqual(controlOf(found), [["release", true], ["hold", true]]);
        assert.ok(triggers(found).includes("defer on release #1"), found.summary());
        // Deferring the hold changes nothing: the release has gone first.
        assert.ok(!tried(found, "violation").has("defer hold"), found.summary());
        assert.ok(tried(found).has("defer hold"), found.summary());
        // A failed model call still leaves the request without an answer.
        const fixed = await stock(sdk(api, stream), { api, fixed: true }).explore(PROMPT);
        assert.deepEqual(fixed.groups.map(({ title }) => title), ["The request gets an answer, after a fault on model"]);
      });
    }
  }
}
