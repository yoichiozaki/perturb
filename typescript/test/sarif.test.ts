/**
 * SARIF 2.1.0 beside junit.xml and changes.xml (ADR 0082): the same log as
 * the Python and .NET command lines, which conformance/compare.py checks
 * byte for byte.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import { SARIF_SCHEMA, artifactUri } from "../src/report.js";
import { ROOT } from "./support.js";

const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-sarif-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

const RULES = [
  "violation",
  "finding",
  "new",
  "incomplete",
  "unsearched",
  "lost",
  "unresolved",
  "persisting",
  "masked",
  "assurance",
  "moved",
];

function perturb(...args: string[]): number | null {
  return spawnSync(process.execPath, [CLI, ...args], {
    cwd: ROOT,
    encoding: "utf8",
  }).status;
}

interface Log {
  readonly $schema: string;
  readonly version: string;
  readonly runs: readonly {
    readonly tool: {
      readonly driver: {
        readonly name: string;
        readonly rules: readonly { readonly id: string }[];
      };
    };
    readonly results: readonly {
      readonly ruleId: string;
      readonly ruleIndex: number;
      readonly level: string;
      readonly message: { readonly text: string };
      readonly locations: unknown;
    }[];
  }[];
}

/**
 * Each result as rule, level and message, after checking the log's frame,
 * its rules and that every result is located at the first line of uri.
 */
function results(file: string, uri: string): [string, string, string][] {
  const log = JSON.parse(readFileSync(file, "utf8")) as Log;
  assert.equal(log.$schema, SARIF_SCHEMA);
  assert.equal(log.version, "2.1.0");
  assert.equal(log.runs.length, 1);
  const run = log.runs[0] as Log["runs"][number];
  assert.equal(run.tool.driver.name, "Perturb");
  assert.deepEqual(
    run.tool.driver.rules.map((r) => r.id),
    RULES,
  );
  return run.results.map((r) => {
    assert.equal(r.ruleIndex, RULES.indexOf(r.ruleId));
    assert.deepEqual(r.locations, [
      {
        physicalLocation: {
          artifactLocation: { uri },
          region: { startLine: 1 },
        },
      },
    ]);
    return [r.ruleId, r.level, r.message.text];
  });
}

describe("SARIF", () => {
  test("the location is the given path, normalized and encoded", () => {
    const cases: [string, string][] = [
      ["experiments/refund.json", "experiments/refund.json"],
      ["./experiments\\.\\refund.json", "experiments/refund.json"],
      ["a//b/", "a/b"],
      ["/srv/repo/x.json", "/srv/repo/x.json"],
      ["\\\\host\\share\\x.json", "/host/share/x.json"],
      ["C:\\work\\x.json", "C%3A/work/x.json"],
      ["a b/ü+%~.json", "a%20b/%C3%BC%2B%25~.json"],
    ];
    for (const [path, uri] of cases) assert.equal(artifactUri(path), uri, path);
  });

  test("a failed arm is an error, and the log is written only when asked", () => {
    const broken = join(SCRATCH, "broken");
    assert.equal(
      perturb(
        "run",
        "experiments/refund.json",
        "--variant",
        "broken",
        "--out",
        broken,
        "--sarif",
      ),
      1,
    );
    assert.deepEqual(
      results(join(broken, "report.sarif"), "experiments/refund.json"),
      [1, 2, 3].map((n) => [
        "violation",
        "error",
        `refund-acknowledgement-loss: trial ${n} treatment: Failed check-1 (max refunds 1, observed 2)`,
      ]),
    );
    assert.equal(perturb("run", "experiments/refund.json", "--out", broken), 0);
    assert.equal(existsSync(join(broken, "report.sarif")), false);
    assert.equal(
      perturb(
        "run",
        "experiments/refund.json",
        "--out",
        broken,
        "--sarif",
        "--sarif",
      ),
      2,
    );
    assert.equal(
      perturb("run", "experiments/refund.json", "--out", broken, "--sarif=yes"),
      2,
    );
    assert.equal(perturb("replay", "experiments/refund.json", "--sarif"), 2);
  });

  test("an exploration and a comparison state their findings", () => {
    const gate = "experiments/explore/refund-gate.json";
    const broken = join(SCRATCH, "explore-broken");
    const fixed = join(SCRATCH, "explore-fixed");
    assert.equal(
      perturb(
        "explore",
        gate,
        "--variant",
        "broken",
        "--out",
        broken,
        "--sarif",
      ),
      1,
    );
    assert.deepEqual(
      results(
        join(broken, "explore.sarif"),
        "experiments/explore/refund-gate.json",
      ),
      [
        [
          "finding",
          "error",
          "refund-gate: finding-1.json: response_loss on issue_refund #1 by agent: check-1",
        ],
      ],
    );
    const cut = join(SCRATCH, "cut");
    assert.equal(
      perturb(
        "explore",
        gate,
        "--variant",
        "broken",
        "--budget",
        "2",
        "--out",
        cut,
        "--sarif",
      ),
      3,
    );
    assert.deepEqual(
      results(
        join(cut, "explore.sarif"),
        "experiments/explore/refund-gate.json",
      ),
      [
        [
          "incomplete",
          "warning",
          "refund-gate: the budget or a stop ended the search",
        ],
      ],
    );
    assert.equal(perturb("explore", gate, "--out", fixed), 0);
    const changes = join(SCRATCH, "changes");
    assert.equal(
      perturb(
        "compare-search",
        join(fixed, "explore.json"),
        join(broken, "explore.json"),
        "--out",
        changes,
        "--sarif",
      ),
      1,
    );
    const uri = artifactUri(join(broken, "explore.json"));
    assert.deepEqual(results(join(changes, "changes.sarif"), uri), [
      [
        "new",
        "error",
        "refund-gate: new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1",
      ],
    ]);
  });
});
