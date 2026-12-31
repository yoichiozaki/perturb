/**
 * perturb migrate (ADR 0083) with the shared cases of conformance/migrate.json:
 * the same files and lines as the Python and .NET command lines, which
 * conformance/compare.py checks byte for byte.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import { TARGET, migrate } from "../src/migration.js";
import { ValidationError } from "../src/model.js";
import { ROOT } from "./support.js";

const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-migrate-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

interface Case {
  readonly name: string;
  readonly input: unknown;
  readonly refused?: boolean;
  readonly error?: string;
  readonly source?: string;
  readonly current?: boolean;
  readonly changes?: readonly string[];
  readonly output?: unknown;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "migrate.json"), "utf8")) as {
  readonly target: string;
  readonly cases: readonly Case[];
};
const MIGRATING = VECTORS.cases.filter((c) => c.refused !== true);

function perturb(...args: string[]): { status: number | null; lines: string[]; stderr: string } {
  const done = spawnSync(process.execPath, [CLI, ...args], { cwd: ROOT, encoding: "utf8" });
  return { status: done.status, lines: done.stdout.split(/\r?\n/).filter((l) => l !== ""), stderr: done.stderr };
}

function folder(name: string): string {
  const path = join(SCRATCH, name);
  mkdirSync(path);
  MIGRATING.forEach((c, n) => writeFileSync(join(path, `${String(n).padStart(2, "0")}.json`), JSON.stringify(c.input)));
  return path;
}

function snapshot(path: string): Map<string, string> {
  return new Map(readdirSync(path).map((name) => [name, readFileSync(join(path, name), "utf8")]));
}

describe("migrate", () => {
  test("the vectors target this contract", () => {
    assert.equal(VECTORS.target, TARGET);
  });

  for (const c of VECTORS.cases) {
    test(c.name, () => {
      const data = new TextEncoder().encode(JSON.stringify(c.input));
      if (c.refused === true) {
        assert.throws(
          () => migrate(data),
          (error: unknown) => error instanceof ValidationError && error.message.includes(c.error ?? ""),
        );
        return;
      }
      const found = migrate(data);
      assert.equal(found.source, c.source);
      assert.equal(found.current, c.current);
      assert.deepEqual(found.changes, c.changes);
      // The written text, keys in order.
      assert.equal(JSON.stringify(JSON.parse(found.text())), JSON.stringify(c.output));
      assert.equal(found.text(), JSON.stringify(c.output, null, 2));
      // Migrating the result changes nothing more.
      assert.equal(migrate(new TextEncoder().encode(found.text())).current, true);
    });
  }

  test("check writes nothing and exits 1 when a definition would change", () => {
    const path = folder("check");
    const before = snapshot(path);
    const { status, lines, stderr } = perturb("migrate", path, "--check");
    assert.equal(status, 1, stderr);
    assert.deepEqual(snapshot(path), before);
    assert.deepEqual(
      lines,
      MIGRATING.flatMap((c, n) => {
        const file = join(path, `${String(n).padStart(2, "0")}.json`);
        return [
          c.current === true ? `Current: ${file}` : `Outdated: ${file} (${c.source})`,
          ...(c.changes ?? []).map((line) => `  ${line}`),
        ];
      }),
    );
  });

  test("migrate in place, then check passes", () => {
    const path = folder("place");
    const current = join(path, "06.json");
    const untouched = readFileSync(current, "utf8");
    const { status, lines, stderr } = perturb("migrate", path);
    assert.equal(status, 0, stderr);
    assert.ok(lines.includes(`Current: ${current}`), lines.join("\n"));
    assert.equal(readFileSync(current, "utf8"), untouched);
    for (const name of readdirSync(path)) {
      assert.equal((JSON.parse(readFileSync(join(path, name), "utf8")) as { apiVersion: string }).apiVersion, TARGET);
    }
    assert.equal(perturb("migrate", path, "--check").status, 0);
    assert.deepEqual(
      readdirSync(path).filter((name) => name.startsWith(".")),
      [],
    );
  });

  test("out writes every file and leaves the sources", () => {
    const path = folder("sources");
    const before = snapshot(path);
    const out = join(SCRATCH, "out", "nested");
    const { status, lines, stderr } = perturb("migrate", path, "--out", out);
    assert.equal(status, 0, stderr);
    assert.deepEqual(snapshot(path), before);
    assert.deepEqual(readdirSync(out).sort(), [...before.keys()].sort());
    assert.ok(lines.includes(`Current: ${join(path, "06.json")}, copied to ${join(out, "06.json")}`), lines.join("\n"));
    const single = join(SCRATCH, "single.json");
    assert.equal(perturb("migrate", join(path, "00.json"), "--out", single).status, 0);
    assert.equal(readFileSync(single, "utf8"), readFileSync(join(out, "00.json"), "utf8"));
  });

  test("an invalid definition leaves every file", () => {
    const path = folder("invalid");
    const record = VECTORS.cases.find((c) => c.name === "a record is never migrated") as Case;
    writeFileSync(join(path, "99.json"), JSON.stringify(record.input));
    const before = snapshot(path);
    const { status, lines, stderr } = perturb("migrate", path);
    assert.equal(status, 2);
    assert.deepEqual(lines, []);
    assert.ok(stderr.includes(`${join(path, "99.json")}: `) && stderr.includes(record.error as string), stderr);
    assert.deepEqual(snapshot(path), before);
    const elsewhere = join(SCRATCH, "x");
    const refused = perturb("migrate", path, "--check", "--out", elsewhere);
    assert.equal(refused.status, 2);
    assert.ok(refused.stderr.includes("--check writes nothing"), refused.stderr);
    assert.equal(existsSync(elsewhere), false);
    assert.equal(perturb("migrate", path, "--check", "--check").status, 2);
  });
});
