/**
 * Output folders (#57): each command claims its folder before it runs or reads
 * anything, with the shared cases of conformance/claims.json.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import { after, describe, test } from "node:test";

import { claim, type Output } from "../src/index.js";
import { REPLACE_WAITS, replaceFile } from "../src/report.js";
import { corpus } from "./semantic.js";
import { ROOT } from "./support.js";

interface File {
  readonly name: string;
  readonly text?: string;
  readonly pad?: number;
  readonly base64?: string;
  readonly folder?: boolean;
}

interface Case {
  readonly name: string;
  readonly output: Output;
  readonly files: readonly File[];
  readonly refused: string | null;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "claims.json"), "utf8")) as {
  readonly cases: readonly Case[];
};
const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-claim-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));
let made = 0;

function folder(): string {
  const path = join(SCRATCH, String(++made));
  mkdirSync(path);
  return path;
}

describe("claim follows the shared cases", () => {
  for (const item of VECTORS.cases) {
    test(item.name, () => {
      const out = join(folder(), "out");
      mkdirSync(out);
      for (const f of item.files) {
        const path = join(out, f.name);
        if (f.folder === true) mkdirSync(path);
        else if (f.base64 !== undefined) writeFileSync(path, Buffer.from(f.base64, "base64"));
        else writeFileSync(path, (f.text as string) + " ".repeat(f.pad ?? 0), "utf8");
      }
      if (item.refused === null) {
        claim(out, item.output);
        return;
      }
      assert.throws(() => claim(out, item.output), {
        message: `${out} holds ${item.refused}; write the ${item.output} to another folder`,
      });
    });
  }

  test("an unknown output is refused", () => {
    assert.throws(() => claim(folder(), "stats" as Output), /Unknown output "stats"/);
    // Nothing writes a semantic result since 2.0 (ADR 0092).
    assert.throws(() => claim(folder(), "semantic" as Output), /Unknown output "semantic"/);
  });
});

function snapshot(root: string): Map<string, string> {
  const files = new Map<string, string>();
  const visit = (path: string): void => {
    for (const name of readdirSync(path).sort()) {
      const entry = join(path, name);
      if (statSync(entry).isDirectory()) visit(entry);
      else files.set(relative(root, entry), readFileSync(entry, "latin1"));
    }
  };
  visit(root);
  return files;
}

function perturb(...args: string[]): { code: number | null; error: string } {
  const result = spawnSync(process.execPath, [CLI, ...args], { cwd: ROOT, encoding: "utf8" });
  return { code: result.status, error: result.stderr };
}

const V1 = '{"apiVersion":"perturb.dev/v1"}';
const V2 = '{"apiVersion":"perturb.dev/v2"}';
const REFUND = join(ROOT, "experiments", "refund.json");

describe("a command claims its folder before it runs or reads anything", () => {
  const cases: [string, string, string[], string][] = [
    ["explore.json", "{}", ["run", "{missing}"], "holds explore.json; write the report"],
    ["run.json", V2, ["report", "{missing}"], "holds a semantic run.json; write the report"],
    ["explore.json", "{}", ["compare", "{missing}", "{missing}"], "holds explore.json; write the report"],
    ["run.json", V1, ["explore", "{missing}"], "holds run.json; write the exploration"],
    ["explore.json", V2, ["explore", "{missing}"], "holds a semantic explore.json; write the exploration"],
    ["run.json", V1, ["pool", "{missing}"], "holds a run record; write the pool"],
    ["campaign.json", "{}", ["pool", "{missing}"], "holds campaign.json; write the pool"],
    ["run.json", V1, ["verify-campaign", "{missing}", "{missing}"], "holds run.json; write the campaign"],
    ["changes.xml", "", ["verify-campaign", "{missing}", "{missing}"], "holds changes.xml; write the campaign"],
    ["pool.json", "{}", ["compare-search", "{missing}", "{missing}"], "holds pool.json; write the comparison"],
  ];
  for (const [held, content, command, message] of cases) {
    test(`${command.slice(0, 2).join(" ")} into a folder with ${held}`, () => {
      const root = folder();
      const out = join(root, "out");
      mkdirSync(out);
      writeFileSync(join(out, held), content, "utf8");
      writeFileSync(join(out, "notes.txt"), "mine", "utf8");
      const before = snapshot(out);
      const missing = join(root, "missing.json");
      const { code, error } = perturb(...command.map((a) => (a === "{missing}" ? missing : a)), "--out", out);
      assert.equal(code, 2, error);
      // The missing input was never read: the folder's message comes first.
      assert.equal(error.trim(), `perturb: ${out} ${message} to another folder`);
      assert.deepEqual(snapshot(out), before);
    });
  }

  test("a dry run claims no folder", () => {
    const out = folder();
    writeFileSync(join(out, "explore.json"), "{}", "utf8");
    const { code, error } = perturb("run", REFUND, "--dry-run", "--out", out);
    assert.equal(code, 0, error);
  });

  test("an exploration removes every finding of the earlier one", () => {
    const out = folder();
    writeFileSync(join(out, "explore.json"), V1, "utf8");
    for (const name of ["finding-1.json", "finding-3.json", "finding-12.json", "finding-x.json"]) {
      writeFileSync(join(out, name), "{}", "utf8");
    }
    const { code, error } = perturb("explore", join(ROOT, "experiments", "explore", "refund-gate.json"), "--out", out);
    assert.equal(code, 0, error);
    assert.deepEqual(readdirSync(out).sort(), ["explore.html", "explore.json", "finding-x.json", "junit.xml"]);
  });

  // The folders that semantic run and semantic explore of 1.x left behind.
  for (const [held, source, command, message] of [
    ["run.json", "records/refund-stale-broken.json", "run", "holds a semantic run.json; write the report"],
    ["run.json", "records/refund-stale-broken.json", "explore", "holds run.json; write the exploration"],
    ["explore.json", "searches/pairs-broken.json", "run", "holds explore.json; write the report"],
    ["explore.json", "searches/pairs-broken.json", "explore", "holds a semantic explore.json; write the exploration"],
  ] as const) {
    test(`${command} does not replace a semantic ${held}`, () => {
      const out = folder();
      writeFileSync(join(out, held), readFileSync(corpus(source)));
      writeFileSync(join(out, "finding-1.json"), "{}", "utf8");
      writeFileSync(join(out, "notes.txt"), "mine", "utf8");
      const kept = snapshot(out);
      const { code, error } = perturb(command, REFUND, "--out", out);
      assert.equal(code, 2);
      assert.ok(error.includes(`${message} to another folder`), error);
      assert.deepEqual(snapshot(out), kept);
    });
  }
});

// A virus scanner or an indexer may hold a new file for a moment, and Windows
// then refuses to replace it. Each refusal waits longer; a hold that outlasts
// the waits, or any other error, fails. Node opens files with delete sharing,
// so the hold is made up here.
test("a replace waits out a brief hold on Windows", () => {
  const attempt = (times: number, windows: boolean, code = "EBUSY"): [boolean, number, number[]] => {
    let calls = 0;
    const waits: number[] = [];
    const move = (): void => {
      calls += 1;
      if (calls <= times) throw Object.assign(new Error(code), { code });
    };
    try {
      replaceFile("a", "b", move, (ms) => void waits.push(ms), windows);
    } catch {
      return [true, calls, waits];
    }
    return [false, calls, waits];
  };
  assert.deepEqual(attempt(2, true), [false, 3, [10, 20]]);
  assert.deepEqual(attempt(99, true, "EPERM"), [true, 8, [...REPLACE_WAITS]]);
  assert.deepEqual(attempt(1, true, "ENOENT"), [true, 1, []]);
  // Elsewhere nothing holds a file this way, so the first refusal is final.
  assert.deepEqual(attempt(1, false), [true, 1, []]);
});
