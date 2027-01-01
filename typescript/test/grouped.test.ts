/**
 * The parallel tool calls of an attached agent on the OpenAI Agents SDK and in
 * a loop of a team's own run as a gather; grouped.ts holds the shared search.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import { controlOf, reorders, tried, triggers } from "./grouped.js";
import { PROMPT, agentsSdk, aiSdk, attempt, ownLoop, stock } from "./stock.js";

reorders("the OpenAI Agents SDK", agentsSdk);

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
