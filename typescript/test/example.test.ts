import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { promisify } from "node:util";

import { ROOT } from "./support.js";

const PACKAGE = join(ROOT, "typescript");

test("the README's first agent finds the second refund and passes the fix", async () => {
  const { stdout } = await promisify(execFile)(process.execPath, [
    join(PACKAGE, "dist", "examples", "first-agent.js"),
  ]);
  const lines = stdout.trim().split(/\r?\n/);
  assert.equal(lines[0], "broken failed");
  assert.equal(lines.at(-1), "fixed passed");
  const broken = lines.slice(1, -1);
  assert.equal(broken.length, 5);
  for (const line of broken) assert.match(line, /^ {2}trial \d treatment: check-1, refunds=2$/);
});

const text = (...path: string[]): string => readFileSync(join(PACKAGE, ...path), "utf8").replace(/\r\n/g, "\n");

test("the README shows each example as it runs", () => {
  for (const name of ["first-agent.ts", "attach-agent.ts"]) {
    const source = text("examples", name);
    assert.ok(text("README.md").includes("```ts\n" + source + "```\n"), `Copy examples/${name} into README.md`);
  }
});

test("the README's attached agent prints the findings the README shows", async () => {
  const { stdout } = await promisify(execFile)(process.execPath, [join(PACKAGE, "dist", "examples", "attach-agent.js")]);
  const printed = stdout.replace(/\r\n/g, "\n").trimEnd();
  assert.ok(printed.startsWith("Perturb found 1 finding in refunds (broken), in 1 group.\n"), printed);
  assert.ok(text("README.md").includes("```text\n" + printed + "\n```\n"), printed);
});
