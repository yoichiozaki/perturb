/**
 * The parallel tool calls of an attached agent run as a gather (ADR 0067, #89),
 * as the parallel harness tests of integrations/agents/test_adapters.py and
 * ParallelHarnessTests.cs show for the other two languages.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import type { Search } from "../src/index.js";
import { OVERSOLD, PROMPT, agentsSdk, aiSdk, attempt, langGraph, made, ownLoop, stock } from "./stock.js";

const RACE = `${OVERSOLD}, after a fault on release`;

function controlOf(found: Search): readonly (readonly [string, boolean])[] {
  return made(found.exploration?.baseline.find((row) => row.arm === "control"));
}

/** The faults a search tried, or those of the candidates with a verdict, each as its kind and operation. */
function tried(found: Search, verdict?: string): ReadonlySet<string> {
  const candidates = found.exploration?.candidates.filter((c) => verdict === undefined || c.verdict === verdict) ?? [];
  return new Set(candidates.flatMap((c) => c.faults.map((fault) => `${fault.kind} ${fault.operation}`)));
}

function triggers(found: Search): readonly string[] {
  return found.groups.find(({ title }) => title === RACE)?.findings.map(({ trigger }) => trigger) ?? [];
}

const CASES = (["chat", "responses"] as const).flatMap((api) =>
  [false, true].flatMap((stream) => [
    [api, stream, "the OpenAI Agents SDK", agentsSdk] as const,
    [api, stream, "the Vercel AI SDK", aiSdk] as const,
    [api, stream, "LangGraph", langGraph] as const,
  ]),
);
for (const [api, stream, name, sdk] of CASES) {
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

test("a loop of a team's own that starts an answer's calls together has the same race", async () => {
  const loop = ownLoop((calls, tools) =>
    Promise.all(
      calls.map(({ function: { name, arguments: input } }) => attempt(() => tools[name].execute(JSON.parse(input)))),
    ),
  );
  const found = await stock(loop).explore(PROMPT);
  assert.deepEqual(controlOf(found), [["release", true], ["hold", true]]);
  assert.ok(triggers(found).includes("defer on release #1"), found.summary());
});

test("calls that run one after another are offered no defer", async () => {
  // The negative control: nothing runs at once, so there is nothing to reorder.
  const own = ownLoop(async (calls, tools) => {
    const results: string[] = [];
    for (const { function: { name, arguments: input } } of calls) {
      results.push(await attempt(() => tools[name].execute(JSON.parse(input))));
    }
    return results;
  });
  for (const loop of [own, aiSdk("chat", false, { toolCallConcurrency: 1 })]) {
    const found = await stock(loop).explore(PROMPT);
    assert.deepEqual(controlOf(found), [["release", false], ["hold", false]]);
    assert.deepEqual([...tried(found)].filter((fault) => fault.startsWith("defer")), []);
  }
});
