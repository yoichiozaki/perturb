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

test("the README shows the example as it runs", () => {
  const source = readFileSync(join(PACKAGE, "examples", "first-agent.ts"), "utf8").replace(/\r\n/g, "\n");
  const readme = readFileSync(join(PACKAGE, "README.md"), "utf8").replace(/\r\n/g, "\n");
  assert.ok(readme.includes("```ts\n" + source + "```\n"), "Copy examples/first-agent.ts into README.md");
});
