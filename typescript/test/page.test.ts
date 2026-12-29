/**
 * The interval the HTML report draws, from the template's own showRate, agrees with stats.json: a declared sampling
 * decides, and otherwise the treatments must differ in some event field, metric, issue, fact or decision.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const template = readFileSync(new URL("../src/report.html", import.meta.url), "utf8");
const source = /\nfunction showRate\(card, rows, sampling\) \{\n[\s\S]*?\n\}\n/.exec(template)?.[0];

interface Shown {
  readonly plot: boolean;
  readonly note: string;
  readonly range: readonly string[];
}

/** What showRate leaves in a summary card for rows, the evaluable treatments of a record. */
function shown(rows: readonly object[], sampling?: string): Shown {
  assert.ok(source, "report.html defines showRate(card, rows, sampling)");
  let plot = true;
  let note = "";
  const range: string[] = [];
  const node = (name: string): object => ({
    classList: { add: () => undefined },
    remove: () => {
      if (name === "svg") plot = false;
    },
    setAttribute: (key: string, value: string) => {
      if (name === ".range") range.push(`${key}=${value}`);
    },
    querySelector: (selector: string) => node(selector),
    set textContent(value: string) {
      if (name === "small") note = value;
    },
  });
  const percentage = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 1 });
  runInNewContext(`${source}\nshowRate(card, rows, sampling);`, {
    card: node("card"),
    rows,
    sampling,
    percentage,
  });
  return { plot, note, range };
}

const inject = { seq: 1, kind: "inject", name: "fail", agent: "agent", rule: 1 };
const row = (changes: object = {}): object => ({
  trial: 1,
  arm: "treatment",
  outcome: "Passed",
  issues: [],
  metrics: { count: 0 },
  events: [inject],
  ...changes,
});

test("a declared independent sampling draws the interval even for one pattern, from exactly 0", () => {
  const page = shown([row(), row()], "independent");
  assert.equal(page.plot, true);
  assert.match(page.note, /^95% Wilson: 0% – /);
  assert.equal(page.range[0], "x1=0%");
});

test("a declared scripted sampling draws no interval even for varied traces", () => {
  const page = shown([row(), row({ metrics: { count: 1 } })], "scripted");
  assert.deepEqual([page.plot, page.note], [false, "Scripted trials. No interval inferred."]);
});

test("undeclared treatments that differ in time, facts or decisions are distinct patterns", () => {
  for (const other of [
    row({ events: [{ ...inject, time: 5 }] }),
    row({ events: [{ ...inject, call: 1 }] }),
    row({ facts: [{ role: "hold", subject: 1 }] }),
    row({ decisions: [{ passed: true, reason: "ok", fact: 1, reference: 0 }] }),
  ]) {
    assert.equal(shown([row(), other]).plot, true, JSON.stringify(other));
  }
  // Negative control: identical treatments are one pattern.
  assert.deepEqual(
    [shown([row(), row()]).plot, shown([row(), row()]).note],
    [false, "One observed pattern. No interval inferred."],
  );
});
