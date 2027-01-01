/**
 * The evidence of semantic profiles (python/tests/test_evidence.py): what the
 * perturb.dev/v2 reader makes of the runs and searches that Perturb 1.20 wrote
 * (ADR 0092), and what a host's tape leaves in an arm that ends early.
 */

import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { EOL } from "node:os";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Fact,
  Injected,
  Receipt,
  SemanticPlan,
  SemanticRun,
  SemanticSearch,
  ValidationError,
  decode,
  readDocument,
  type Run,
  type Tape,
} from "../src/index.js";
import { pythonJson } from "../src/report.js";
import { judge, simulate } from "../src/semantic_refund.js";
import { corpus, frozen, profiled } from "./semantic.js";
import { ROOT, commandLine } from "./support.js";

type Json = { [key: string]: unknown };

function conformance(name: string): unknown {
  return JSON.parse(readFileSync(join(ROOT, "conformance", name), "utf8"));
}

function search(name: string): Json {
  return JSON.parse(readFileSync(corpus(`searches/${name}.json`), "utf8")) as Json;
}

function bytes(value: unknown): Uint8Array {
  return new TextEncoder().encode(typeof value === "string" ? value : JSON.stringify(value));
}

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

/** The v3 record read back from its JSON text, field for field. */
function roundTrip(result: Run): void {
  const document = plain(result.document());
  assert.deepEqual(plain(readDocument(decode(JSON.stringify(document))).document()), document);
}

describe("what Perturb 1.20 wrote in perturb.dev/v2", () => {
  for (const domain of ["refund", "policy", "authority"]) {
    const vectors = conformance(`semantic-${domain}.json`) as [string, string, string, string][];
    test(`${domain}.v1: ${vectors.length} cases decide their verdicts`, () => {
      for (const [value, variant, verdict, reason] of vectors) {
        const result = frozen(`${domain}-${value}-${variant}`);
        const where = `${domain} ${value} ${variant}`;
        assert.deepEqual(result.design.document(), new SemanticPlan(`${domain}.v1`, value, 1, 42).document(), where);
        assert.deepEqual([result.variant, result.verdict], [variant, verdict], where);
        assert.equal(result.results[0]?.outcome, "Passed", where);
        assert.equal(result.results[1]?.arm, "treatment", where);
        assert.ok(result.results[1]?.events.some((e) => e.rule === 1), where);
        if (reason) assert.ok(result.decisions[1]?.some((d) => d.reason === reason), where);
        // An unknown decision is written with passed null, and each issue names its decision.
        const rows = result.document()["results"] as { issues: string[]; decisions: { passed: unknown }[] }[];
        for (const row of rows) {
          row.decisions.forEach((d, j) => {
            const issue = d.passed === true ? null : `${d.passed === null ? "missing" : "check"}-${j + 1}`;
            assert.equal(issue === null || row.issues.includes(issue), true, where);
            assert.ok(d.passed === true || d.passed === false || d.passed === null, where);
          });
        }
      }
    });
  }

  const lines = (conformance("semantic-lines.json") as { files: Record<string, { exit: number; lines: string[] }> }).files;
  for (const [name, expected] of Object.entries(lines)) {
    // The lines are those of 1.20's semantic verify and semantic verify-search.
    test(`${name} keeps its bytes and its lines`, async () => {
      const path = corpus(name);
      const data = readFileSync(path);
      const found = name.startsWith("searches/") ? SemanticSearch.parse(data) : SemanticRun.parse(data);
      assert.equal(pythonJson(found.document(), "compact"), data.toString("utf8"));
      const command = name.startsWith("searches/") ? "verify-search" : "replay";
      const { code, output, error } = await commandLine([command, path], ROOT);
      assert.deepEqual([code, error], [expected.exit, ""]);
      assert.deepEqual(output.split(EOL), [...expected.lines, ""]);
    });
  }

  test("the corpus is whole", () => {
    // 65 shared cases, 9 runs that are longer or ended early, 15 of a proposal
    // host and 8 searches, from 4 plans; each file has its lines.
    const files = (kind: string): string[] => readdirSync(corpus(kind)).map((name) => `${kind}/${name}`);
    assert.deepEqual(
      ["definitions", "records", "searches"].map((kind) => files(kind).length),
      [4, 89, 8],
    );
    assert.deepEqual([...files("records"), ...files("searches")].sort(), Object.keys(lines).sort());
  });
});

describe("semantic plans", () => {
  test("a plan names a declared case of a known profile, with bounded trials", () => {
    const design = JSON.parse(readFileSync(corpus("definitions/refund.json"), "utf8")) as Json;
    const plan = SemanticPlan.parse(bytes(design));
    assert.deepEqual(plan.document(), design);
    assert.throws(() => new SemanticPlan("refund.v2", "stale"), /^ValidationError: Unknown semantic profile$/);
    assert.throws(() => new SemanticPlan("refund.v1", "private"), /Case outside the declared semantic profile/);
    assert.throws(() => new SemanticPlan("refund.v1", "stale", 5), /Expected an integer from 1 to 4/);
    for (const [changes, message] of [
      [{ apiVersion: "perturb.dev/v1" }, /Expected a v2 semantic design/],
      [{ trials: 5 }, /Expected an integer from 1 to 4/],
      [{ seed: "1" }, /Expected an integer from 0 to 1000000/],
      [{ extra: 1 }, /Expected non-null fields/],
    ] as [Json, RegExp][]) {
      assert.throws(() => SemanticPlan.parse(bytes({ ...design, ...changes })), message);
    }
    // A float is not an integer, even when it equals one.
    const text = JSON.stringify(design).replace('"seed":42', '"seed":42.0');
    assert.throws(() => SemanticPlan.parse(bytes(text)), /Expected an integer from 0 to 1000000/);
    assert.throws(() => SemanticPlan.parse(new Uint8Array(65537).fill(0x20)), /Semantic design exceeds 64 KiB/);
  });
});

/** What a call threw, or null: an assertion inside a scenario would only end its arm as an Infrastructure Error. */
function refusal(work: () => void): string | null {
  try {
    work();
  } catch (error) {
    return error instanceof Error ? `${error.constructor.name}: ${error.message}` : String(error);
  }
  return null;
}

describe("semantic evidence", () => {
  test("every claim uses only earlier snapshots", () => {
    const ledger = new Fact("ledger", { subject: 1, value: 0, revision: 1 });
    const prefix = [
      new Fact("request", { subject: 1 }),
      ledger,
      new Fact("available", { subject: 1, value: 1, revision: 1 }),
    ];
    const claims = [
      new Fact("reply", { subject: 1, value: 1 }),
      new Fact("ledger", { subject: 1, value: 1, revision: 2 }),
      new Fact("reply", { subject: 1, value: 1 }),
    ];
    const end = [new Fact("closed", { subject: 1 })];
    const [, truth, support, posted] = judge("stale", [...prefix, ...claims, ...end], null);
    assert.deepEqual([truth?.reason, truth?.fact, truth?.reference], ["truth", 4, 2]);
    assert.ok(support?.passed && posted?.passed);
    assert.equal(judge("stale", [...prefix, ...end], null)[1]?.reason, "silence");
    assert.equal(judge("stale", prefix, null)[1]?.passed, null);
    assert.throws(() => judge("stale", [...prefix, ledger], null), ValidationError);
  });

  test("a defective producer latches even if its error is caught, and the tape closes", async () => {
    const tapes: Tape[] = [];
    const refused: (string | null)[] = [];
    const result = await profiled("refund.v1", "stale", {
      scenario: async (_session, tape) => {
        tapes.push(tape);
        refused.push(refusal(() => tape.add(new Fact("PRIVATE_SENTINEL"))));
      },
    });
    assert.match(refused[0] ?? "", /^ValidationError: /);
    assert.deepEqual(
      result.results.map((r) => r.outcome),
      ["Infrastructure Error"],
    );
    assert.ok(!JSON.stringify(result.document()).includes("PRIVATE_SENTINEL"));
    assert.match(refusal(() => tapes[0]?.add(new Fact("request", { subject: 1 }))) ?? "", /^Error: Session ended/);
    roundTrip(result);
  });

  test("a fact with an anchor, or one its profile refuses, latches the arm", async () => {
    for (const fact of [new Fact("request", { subject: 1, anchor: 1 }), new Fact("posting", { subject: 1 })]) {
      const refused: (string | null)[] = [];
      const result = await profiled("refund.v1", "stale", {
        scenario: async (_session, tape) => {
          refused.push(refusal(() => tape.add(fact)));
        },
      });
      assert.match(refused[0] ?? "", /^ValidationError: /, fact.role);
      assert.deepEqual(
        result.results.map((r) => r.outcome),
        ["Infrastructure Error"],
      );
    }
  });

  test("an unhandled injection ends its arm without a projection", async () => {
    // The intervention fails the treatment's model call with the arm's own
    // signal, which this host does not catch (R-OUT-6).
    const result = await profiled("proposal.v1", "swap", {
      interventions: { swap_subject: async () => "fail" },
      scenario: async (session, tape) => {
        await session.call("model", async () => 1);
        tape.add(new Fact("proposed", { subject: 1, value: 1, unit: 1 }));
        tape.add(new Fact("dispatched", { subject: 1, value: 1 }));
        await session.write("post", async () => new Receipt(true, true));
        tape.add(new Fact("posted", { subject: 1, value: 1 }));
        tape.add(new Fact("history"));
        tape.add(new Fact("resolved", { subject: 1, value: 1 }));
      },
    });
    assert.deepEqual(
      result.results.map((r) => [r.outcome, r.issues]),
      [
        ["Passed", []],
        ["Failed", ["unhandled"]],
      ],
    );
    assert.deepEqual([result.results[1]?.facts, result.results[1]?.decisions], [[], []]);
    assert.equal(result.verdict, "violation");
    roundTrip(result);
  });

  test("a signal the arm did not raise is the host's error, without a projection", async () => {
    const result = await profiled("refund.v1", "stale", {
      scenario: async (session, tape) => {
        await simulate(session, tape, "stale", true);
        if (session.treatment) throw new Injected("timeout");
      },
    });
    assert.deepEqual(
      result.results.map((r) => [r.outcome, r.issues]),
      [
        ["Passed", []],
        ["Infrastructure Error", ["infrastructure"]],
      ],
    );
    assert.deepEqual([result.results[1]?.facts, result.results[1]?.decisions], [[], []]);
    assert.equal(result.verdict, "incomplete");
    roundTrip(result);
  });

  test("a stop, a cancellation and a deadline never publish a pass", async () => {
    const stopped = await profiled("refund.v1", "stale", { stop: () => true });
    assert.deepEqual(stopped.results[0]?.issues, ["aborted"]);
    assert.equal(stopped.verdict, "incomplete");
    roundTrip(stopped);

    const controller = new AbortController();
    await assert.rejects(
      profiled("refund.v1", "stale", {
        signal: controller.signal,
        scenario: () => {
          setTimeout(() => controller.abort(new Error("cancelled by the caller")), 10);
          return new Promise(() => {});
        },
      }),
      /cancelled by the caller/,
    );

    const timeout = await profiled("refund.v1", "stale", {
      changes: { deadline_ms: 100 },
      scenario: async (_session, tape) => {
        tape.add(new Fact("request", { subject: 1 }));
        await new Promise((resolve) => setTimeout(resolve, 1000));
      },
    });
    assert.deepEqual(timeout.results[0]?.issues, ["deadline"]);
    assert.deepEqual(timeout.results[0]?.facts, []);
    roundTrip(timeout);
  });

  test("a projection overflow latches, and a treatment without its call is not exposed", async () => {
    const refused: (string | null)[] = [];
    const overflow = await profiled("refund.v1", "stale", {
      scenario: async (_session, tape) => {
        for (let i = 0; i < 64; i += 1) tape.add(new Fact("reply", { subject: 1, value: 1 }));
        refused.push(refusal(() => tape.add(new Fact("closed", { subject: 1 }))));
      },
    });
    assert.deepEqual(refused, ["ValidationError: An arm reports at most 64 facts"]);
    assert.equal(overflow.results[0]?.outcome, "Infrastructure Error");
    const skipped = await profiled("refund.v1", "stale", {
      scenario: async (session, tape) => {
        if (!session.treatment) await simulate(session, tape, "stale", true);
      },
    });
    assert.equal(skipped.verdict, "incomplete");
    assert.ok(skipped.results[1]?.issues.includes("miss-1"));
    roundTrip(skipped);
  });

  test("a reported fact is anchored after the events before it", async () => {
    const control = (await profiled("refund.v1", "stale")).results[0];
    const facts = control?.facts ?? [];
    const events = control?.events.length ?? 0;
    assert.ok(facts.length > 0);
    assert.ok(facts.every((f, i) => f.anchor <= events && (i === 0 || (facts[i - 1] as Fact).anchor <= f.anchor)));
    assert.ok(facts.some((f) => f.anchor > 0));
  });
});

describe("semantic records", () => {
  const fixed = JSON.parse(readFileSync(corpus("records/refund-stale-fixed.json"), "utf8")) as Json;

  test("every rejection vector is refused", () => {
    for (const [field, value] of conformance("semantic-rejections.json") as [string, unknown][]) {
      const doc = plain(fixed);
      const parts = field.split(".");
      const key = parts.pop() as string;
      let node = doc as unknown as Record<string, unknown>;
      for (const part of parts) node = node[part] as Record<string, unknown>;
      node[key] = value;
      assert.throws(() => SemanticRun.parse(bytes(doc)), ValidationError, field);
    }
    assert.throws(() => SemanticRun.parse(bytes(`{"variant":"fixed",${JSON.stringify(fixed).slice(1)}`)), ValidationError);
    assert.throws(() => SemanticRun.parse(new Uint8Array(4 * 1024 * 1024 + 1).fill(0x20)), /exceeds structural budget/);
    // Each count is checked over the bytes, before the record is decoded.
    for (const [mark, limit] of [["{", 18000], ["[", 64], [",", 100000]] as [string, number][]) {
      const text = JSON.stringify({ ...fixed, variant: mark.repeat(limit) });
      assert.throws(() => SemanticRun.parse(bytes(text)), /^ValidationError: Semantic record exceeds structural budget$/, mark);
    }
  });

  test("a row that ended early keeps no facts", () => {
    for (const [name, outcome, issue] of [
      ["refund-stale-fixed-stopped", "Aborted", "aborted"],
      ["refund-stale-fixed-deadline", "Aborted", "deadline"],
      ["refund-stale-fixed-infrastructure", "Infrastructure Error", "infrastructure"],
      ["proposal-swap-fixed-unhandled", "Failed", "unhandled"],
    ] as const) {
      const result = frozen(name);
      const last = result.results.at(-1);
      assert.deepEqual([last?.outcome, last?.issues], [outcome, [issue]], name);
      assert.deepEqual([result.facts.at(-1), result.decisions.at(-1)], [[], []], name);
      const forged = plain(result.document());
      const row = (forged["results"] as Json[]).at(-1) as Json;
      const slot = last?.arm === "control" ? 1 : 65;
      row["facts"] = [{ slot, fact: { role: "request", subject: 1, value: 0, revision: 0, actor: 0, unit: 0, source: 0, complete: true, anchor: 0 } }];
      assert.throws(() => SemanticRun.parse(bytes(forged)), /^ValidationError: Terminal rows must discard incomplete projections$/, name);
    }
    // A treatment that never made its call was not exposed, and its control passed.
    const missed = frozen("refund-stale-fixed-miss");
    assert.equal(missed.results[0]?.outcome, "Passed");
    assert.ok(missed.results[1]?.issues.includes("miss-1"));
    assert.equal(missed.verdict, "incomplete");
  });

  test("a float where the derivation writes an integer differs from the evidence", () => {
    const text = JSON.stringify(fixed);
    const ok = '"decisions":[{"passed":true,"reason":"ok","fact":0,';
    assert.ok(text.includes(ok));
    for (const number of ["0.0", "1e400"]) {
      const forged = text.replace(ok, ok.replace('"fact":0,', `"fact":${number},`));
      assert.throws(() => SemanticRun.parse(bytes(forged)), /^ValidationError: Semantic derivation differs from evidence$/);
    }
  });

  test("decoded floats are written as Python writes the float it read", () => {
    assert.equal(
      pythonJson(decode('{"a":1.50,"b":1e400,"c":-0.0,"d":1E5,"e":-1e999}'), "compact"),
      '{"a":1.5,"b":Infinity,"c":-0.0,"d":100000.0,"e":-Infinity}',
    );
  });
});

describe("semantic searches", () => {
  test("a partial, an empty and a stopped search are incomplete", () => {
    const partial = SemanticSearch.parse(bytes(search("pairs-fixed-budget-1")));
    assert.equal(partial.verdict, "incomplete");
    assert.deepEqual(partial.document()["omitted"], [{ case: "change", reason: "budget" }]);
    const empty = SemanticSearch.parse(bytes(search("empty-fixed")));
    assert.deepEqual([empty.verdict, empty.runs.length], ["incomplete", 0]);
    const stopped = SemanticSearch.parse(bytes(search("pairs-fixed-stopped")));
    assert.equal(stopped.findings.length, 0);
    assert.equal(stopped.document()["unknown"], 1);
    assert.equal(stopped.document()["observed"], 0);
    assert.equal((stopped.document()["omitted"] as Json[])[0]?.["reason"], "stopped");
    const result = SemanticSearch.parse(bytes(search("pairs-broken")));
    assert.deepEqual(
      result.findings.map((plan) => plan.case),
      ["preserve", "change"],
    );
  });

  test("each run of a search is held to a record's budget as Python writes it, in ASCII", () => {
    const limits = conformance("semantic-search-budgets.json") as {
      run_limit: number; search_limit: number; raw_padding: number; non_ascii_count: number;
    };
    const found = search("pairs-fixed");
    const runs = found["runs"] as Json[];
    const text = JSON.stringify(found);
    const padded = text.replace('"runs":[{', `"runs":[{${" ".repeat(limits.raw_padding)}`);
    assert.notEqual(padded, text);
    assert.deepEqual(SemanticSearch.parse(bytes(padded)).document(), found);
    assert.throws(
      () => SemanticSearch.parse(bytes(text + " ".repeat(limits.search_limit))),
      /Semantic search exceeds structural budget/,
    );
    const widened = (n: number): string =>
      JSON.stringify({ ...found, runs: [{ ...runs[0], variant: "\u00e9".repeat(n) }, ...runs.slice(1)] });
    const empty = { ...runs[0], variant: "" };
    const length = Buffer.byteLength(pythonJson(empty, "compact"));
    const boundary = (n: number): string =>
      JSON.stringify({ ...found, runs: [{ ...empty, variant: "a".repeat(n) }, ...runs.slice(1)] });
    assert.throws(() => SemanticSearch.parse(bytes(boundary(limits.run_limit - length))), (error: Error) =>
      !error.message.includes("record exceeds structural budget"));
    assert.throws(() => SemanticSearch.parse(bytes(boundary(limits.run_limit - length + 1))), /Semantic record exceeds structural budget/);
    // 1.4 MB as UTF-8, but 4.2 MB once each character is written as an escape: the run is over budget.
    assert.throws(() => SemanticSearch.parse(bytes(widened(limits.non_ascii_count))), /^ValidationError: Semantic record exceeds structural budget$/);
    assert.throws(() => SemanticSearch.parse(bytes(widened(10))), /Expected a short ASCII label/);
    const forged = text.replace('"fact":0,', '"fact":1e400,');
    assert.notEqual(forged, text);
    assert.throws(() => SemanticSearch.parse(bytes(forged)), /^ValidationError: Semantic derivation differs from evidence$/);
    assert.throws(() => SemanticSearch.parse(bytes({ ...found, observed: 1 })), /Invalid semantic search report/);
  });

  test("a search names its catalog, holds each candidate it owes and no other", () => {
    const found = search("pairs-broken");
    const plans = found["plans"] as Json[];
    const runs = found["runs"] as Json[];
    const message = (changes: Json): string => {
      try {
        SemanticSearch.parse(bytes({ ...found, ...changes }));
        return "accepted";
      } catch (error) {
        return String(error);
      }
    };
    assert.equal(message({ plans: [...plans, plans[0]] }), "ValidationError: Invalid semantic search size");
    assert.equal(
      message({ plans: [...plans].reverse(), runs: [...runs].reverse() }),
      "ValidationError: Inconsistent case catalog",
    );
    for (const other of [plans[1], { ...plans[1], case: "late" }]) {
      assert.equal(message({ plans: [other, plans[1]] }), "ValidationError: Expected distinct policy.v1 transformations");
    }
    assert.equal(message({ runs: [...runs].reverse() }), "ValidationError: Search evidence belongs to another case");
    assert.equal(message({ budget: 1 }), "ValidationError: Invalid semantic search");
    assert.equal(message({ runs: runs.slice(0, 1) }), "ValidationError: Missing candidate");
    assert.equal(message({ variant: "other" }), "ValidationError: Invalid semantic search");
    assert.equal(message({}), "accepted");
    // Nothing follows a run that ended early: a later case is not spliced in.
    const ended = search("pairs-fixed-stopped");
    const spliced = { ...ended, runs: [(ended["runs"] as Json[])[0], (search("pairs-fixed")["runs"] as Json[])[1]] };
    assert.throws(() => SemanticSearch.parse(bytes(spliced)), /^ValidationError: Search evidence belongs to another case$/);
  });
});
