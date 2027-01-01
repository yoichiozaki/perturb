/**
 * One command-line grammar in the three command lines (#58, ADR 0046), with
 * the shared cases of conformance/arguments.json.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import { SCAFFOLDS } from "../src/arguments.js";
import { SDK_VERSION } from "../src/model.js";
import { ROOT } from "./support.js";

interface Case {
  readonly name: string;
  readonly args: readonly string[];
  readonly exit: number;
  readonly stdout?: string;
  readonly error?: string;
  readonly parser?: string;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "arguments.json"), "utf8")) as {
  readonly cases: readonly Case[];
  readonly validate: { readonly files: readonly string[]; readonly order: readonly string[] };
};
const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const REFUND = join(ROOT, "experiments", "refund.json");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-arguments-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));
let made = 0;

function folder(): string {
  const path = join(SCRATCH, String(++made));
  mkdirSync(path);
  return path;
}

function perturb(args: readonly string[], cwd: string): { status: number | null; stdout: string; stderr: string } {
  return spawnSync(process.execPath, [CLI, ...args], { cwd, encoding: "utf8" });
}

describe("one grammar for the three command lines", () => {
  for (const item of VECTORS.cases) {
    test(item.name, () => {
      const cwd = folder();
      const result = perturb(
        item.args.map((arg) => arg.replaceAll("{refund}", REFUND)),
        cwd,
      );
      assert.equal(result.status, item.exit, `${result.stdout}\n${result.stderr}`);
      if (item.stdout !== undefined) {
        assert.ok(result.stdout.includes(item.stdout.replaceAll("{version}", SDK_VERSION)), result.stdout);
      }
      if (item.error !== undefined) assert.ok(result.stderr.includes(`error: ${item.error}`), result.stderr);
      if (item.parser !== undefined) {
        assert.equal(result.stderr.trimEnd().split("\n").at(-1)?.trimEnd(), `${item.parser}: error: ${item.error}`);
      }
      // Each case refuses, prints or dry-runs: nothing is written.
      assert.deepEqual(readdirSync(cwd), []);
    });
  }

  test("validate reads the files of a folder in code point order", () => {
    const place = folder();
    for (const name of VECTORS.validate.files) {
      if (name.endsWith("/")) mkdirSync(join(place, name.slice(0, -1)));
      else copyFileSync(REFUND, join(place, name));
    }
    const result = perturb(["validate", place], place);
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(
      result.stdout.split(/\r?\n/).filter((line) => line !== ""),
      VECTORS.validate.order.map((name) => `Valid: ${join(place, name)}`),
    );
  });

  for (const agent of SCAFFOLDS) {
    test(`init --agent ${agent} writes a toy agent and its host, and overwrites neither`, () => {
      const [toy, host] = ["toy-agent.mts", "perturb-host.mts"] as const;
      const place = folder();
      const read = (name: string): string => readFileSync(join(place, name), "utf8");
      const written = perturb(["init", "--agent", agent], place);
      assert.equal(written.status, 0, written.stderr);
      assert.deepEqual(written.stdout.split(/\r?\n/), [
        `Created ${toy}`,
        `Created ${host}`,
        `Next: node ${host} explore`,
        "",
      ]);
      assert.deepEqual(readdirSync(place).sort(), [host, toy]);
      const runs = read(host);
      assert.ok(runs.includes('await runHost(support, { variants: ["main", "broken"] })'), runs);
      assert.ok(read(toy).includes(`perturb init --agent ${agent}.`), read(toy));
      assert.ok(read(toy).includes('harness.case("refund", "Please refund order-1.");'), read(toy));
      // Nothing is overwritten, and nothing is written when one file exists.
      unlinkSync(join(place, toy));
      const again = perturb(["init", "--agent", agent], place);
      assert.deepEqual(
        [again.status, again.stdout, again.stderr.trimEnd()],
        [2, "", `perturb: ${host} exists; run init --agent in another folder`],
      );
      assert.deepEqual(readdirSync(place), [host]);
      assert.equal(read(host), runs);
    });
  }

  test("explore stops on a stop file", () => {
    const place = folder();
    const stop = join(place, "stop");
    writeFileSync(stop, "");
    const out = join(place, "found");
    const result = perturb(
      ["explore", join(ROOT, "experiments", "explore", "refund.json"), "--stop-file", stop, "--out", out],
      place,
    );
    assert.equal(result.status, 3, `${result.stdout}\n${result.stderr}`);
    const found = JSON.parse(readFileSync(join(out, "explore.json"), "utf8")) as { complete: boolean; verdict: string };
    assert.deepEqual([found.complete, found.verdict], [false, "incomplete"]);
  });
});
