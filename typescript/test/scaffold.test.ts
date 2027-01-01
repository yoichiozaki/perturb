/**
 * What perturb init --agent writes type-checks and runs (ADR 0057, #89), as
 * conformance/adapters.py checks Python's. Each scaffold is written inside the
 * package's build, where its imports resolve as in a project that installed
 * them, and runs on the real SDK of its framework with a scripted model.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import { ROOT } from "./support.js";

const PACKAGE = join(ROOT, "typescript");
const CLI = join(PACKAGE, "dist", "src", "cli.js");
const HOST = "perturb-host.mts";
const TOY = "toy-agent.mts";
const SCRATCH = mkdtempSync(join(PACKAGE, "dist", "scaffold-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

interface Done {
  readonly status: number | null;
  readonly stdout: string;
  readonly stderr: string;
}

function node(cwd: string, ...args: string[]): Done {
  // A gate on CI would add this suite's findings to the job's summary.
  const env = { ...process.env, GITHUB_STEP_SUMMARY: "" };
  const { status, stdout, stderr } = spawnSync(process.execPath, args, { cwd, env, encoding: "utf8" });
  return { status, stdout: stdout.replaceAll("\r\n", "\n"), stderr };
}

/** A folder of its own, removed with the others at the end, with the agent's scaffold in it. */
function scaffold(agent: string): string {
  const place = mkdtempSync(join(SCRATCH, `${agent}-`));
  const { status, stderr } = node(place, CLI, "init", "--agent", agent);
  assert.equal(status, 0, stderr);
  return place;
}

/** The new findings of each broken agent. Only an agent on a model can be asked for one refund twice in an answer. */
const LOST = "response_loss on issue_refund #1";
const TWICE = "repeated_call on model #2";
const AGENTS: readonly (readonly [string, readonly string[]])[] = [
  ["plain", [LOST]],
  ["openai", [TWICE, LOST]],
  ["openai-agents", [TWICE, LOST]],
  ["ai-sdk", [TWICE, LOST]],
];

for (const [agent, findings] of AGENTS) {
  describe(`init --agent ${agent}`, () => {
    test("type-checks strictly, with types that Node.js can strip", () => {
      const place = scaffold(agent);
      const compiler = join(PACKAGE, "node_modules", "typescript", "bin", "tsc");
      const strict = [
        "--strict",
        "--exactOptionalPropertyTypes",
        "--noUncheckedIndexedAccess",
        "--noPropertyAccessFromIndexSignature",
        "--noImplicitOverride",
        "--noImplicitReturns",
        "--noUnusedLocals",
        "--noUnusedParameters",
        "--verbatimModuleSyntax",
        "--erasableSyntaxOnly",
        "--declaration",
        "--target",
        "es2023",
      ];
      const project = ["--ignoreConfig", "--skipLibCheck", "--types", "node", "--module", "nodenext"];
      const emit = ["--allowImportingTsExtensions", "--emitDeclarationOnly", "--outDir", "types", "--rootDir", PACKAGE];
      const checked = node(place, compiler, ...project, ...strict, ...emit, TOY, HOST);
      assert.equal(checked.status, 0, checked.stdout);
    });

    test("accepts and gates its main agent, and gates its broken one out", () => {
      const place = scaffold(agent);
      const host = (code: number, ...args: string[]): string => {
        const { status, stdout, stderr } = node(place, HOST, ...args);
        assert.equal(status, code, `${args.join(" ")}\n${stdout}\n${stderr}`);
        return stdout;
      };
      const offered = host(0, "capabilities");
      assert.ok(offered.startsWith("Agent: refunds\n"), offered);
      assert.ok(offered.includes("\n  issue_refund   write  declared  commit probe\n"), offered);
      // The main agent has no finding, so the baseline holds none for the gate to forgive.
      const accepted = host(0, "accept", "--baseline", "baseline");
      assert.ok(accepted.includes("Perturb found no finding in refunds, case refund (main).\n"), accepted);
      host(0, "gate", "--baseline", "baseline");
      const broken = host(1, "gate", "--baseline", "baseline", "--variant", "broken", "--out", "broken");
      const gated = broken.split("\n").filter((line) => line.startsWith("  new finding-"));
      assert.equal(gated.length, findings.length, broken);
      findings.forEach((finding, n) => {
        const line = gated[n] ?? "";
        assert.ok(line.startsWith(`  new finding-${n + 1}: ${finding} by refunds (before: passed): `), broken);
      });
      host(1, "reproduce", join("broken", "search", "refund", "finding-1.json"), "--variant", "broken");
    });
  });
}
