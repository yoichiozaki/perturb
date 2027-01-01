/**
 * The shared vectors that need the built-in targets: the stand-in model's
 * draws, runs and forged assurances of sampling.json and the cases of
 * relations.json, run by the TypeScript engine and read back by its reader.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";
import { runInNewContext } from "node:vm";

import {
  Experiment,
  Fault,
  Injected,
  Run,
  ValidationError,
  builtin,
  comparison,
  decode,
  pool,
  readDocument,
  run,
  statistics,
  type Session,
} from "../src/index.js";
import { misreads } from "../src/targets.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const SAMPLING = decode(readFileSync(join(ROOT, "conformance", "sampling.json"), "utf8"));
const RELATIONS = JSON.parse(readFileSync(join(ROOT, "conformance", "relations.json"), "utf8")) as Json;
const BASE = JSON.parse(readFileSync(join(ROOT, SAMPLING["base"] as string), "utf8")) as Json;
const RUNS = SAMPLING["runs"] as Json[];
const DRAWS = SAMPLING["misreads"] as Record<string, number[]>;

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(changes: Json): Json {
  const document = plain(BASE);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) delete document[key];
    else document[key] = value;
  }
  return document;
}

async function execute(changes: Json, variant: string, seed?: number): Promise<Run> {
  const plan = Experiment.parse(definition(seed === undefined ? changes : { ...changes, seed }));
  const [scenario, operations] = builtin(plan.target, variant);
  return run(plan, scenario, { target: plan.target, operations, variant });
}

const cache = new Map<string, Promise<Run>>();
function sampled(name: string): Promise<Run> {
  let found = cache.get(name);
  if (found === undefined) {
    const c = RUNS.find((r) => r["name"] === name) as Json;
    found = execute(c["changes"] as Json, c["variant"] as string);
    cache.set(name, found);
  }
  return found;
}

describe("sampling.json with the outage target", () => {
  test("the stand-in model misreads about one trial in ten", () => {
    for (const [seed, trials] of Object.entries(DRAWS)) {
      const drawn = Array.from({ length: 100 }, (_, i) => i + 1).filter((n) => misreads(Number(seed), n));
      assert.deepEqual(drawn, trials);
    }
    let total = 0;
    for (let s = 1; s <= 100; s += 1) for (let n = 1; n <= 100; n += 1) total += Number(misreads(s, n));
    assert.equal(total, 983);
  });

  for (const seed of Object.keys(DRAWS).sort()) {
    for (const variant of ["broken", "fixed"]) {
      test(`a misread retries the refund: seed ${seed}, ${variant}`, async () => {
        const result = await execute({ trials: 100 }, variant, Number(seed));
        const treatments = result.results.filter((r) => r.arm === "treatment");
        const retried = treatments.filter((r) => r.metrics.get("retries")).map((r) => r.trial);
        assert.deepEqual(retried, DRAWS[seed]);
        for (const r of result.results.filter((row) => row.arm === "control")) {
          assert.deepEqual([...r.metrics], [
            ["refunds", 1],
            ["retries", 0],
          ]);
        }
        // Without an idempotency key the retry posts a second refund.
        const twice = treatments.filter((r) => r.metrics.get("refunds") === 2).map((r) => r.trial);
        assert.deepEqual(twice, variant === "broken" ? retried : []);
      });
    }
  }

  for (const c of RUNS) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await sampled(c["name"] as string);
      assert.equal(result.verdict, c["verdict"]);
      assert.equal(result.passed, c["verdict"] === "passed");
      const document = result.document();
      assert.deepEqual(
        plain(document)["assurance"] ?? "absent",
        c["assurance"] === null ? "absent" : c["assurance"],
      );
      const failed = result.results.filter((r) => r.outcome === "Failed");
      assert.deepEqual(
        failed.map((r) => r.trial),
        c["failed"],
      );
      assert.ok(failed.every((r) => r.arm === "treatment"));
      assert.equal(statistics(result).wilson95 !== null, c["wilson"]);
      assert.deepEqual(plain(readDocument(plain(document)).document()), plain(document));
    });
  }

  test("the same evidence without a declaration passes", async () => {
    // Negative control: 20 clean treatments pass a v1 definition, which claims
    // nothing about a rate; declared with a tolerance they are too few.
    const [old, now] = await Promise.all([sampled("v1-broken"), sampled("20-broken")]);
    assert.deepEqual([old.verdict, now.verdict], ["passed", "incomplete"]);
    const rows = (r: Run): unknown[] => r.results.map((x) => [x.trial, x.arm, x.outcome, [...x.metrics]]);
    assert.deepEqual(rows(old), rows(now));
    assert.throws(() => now.assertPassed(), /too_few/);
  });

  for (const c of SAMPLING["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = plain((await sampled(c["run"] as string)).document());
      for (const edit of c["edits"] as Json[]) {
        const path = edit["path"] as (string | number)[];
        let node = document as Record<string | number, unknown>;
        for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
        const last = path[path.length - 1] as string | number;
        if (edit["remove"]) delete node[last];
        else node[last] = edit["value"];
      }
      let found;
      try {
        found = readDocument(document);
      } catch (error) {
        if (!(error instanceof ValidationError)) throw error;
        assert.ok(!("accepted" in c), `refused ${c["name"] as string}: ${error.message}`);
        return;
      }
      assert.ok("accepted" in c, `accepted the forgery ${c["name"] as string}`);
      assert.equal(found.verdict, (c["accepted"] as Json)["verdict"]);
      assert.deepEqual(plain(found.document()), plain(document));
    });
  }

  for (const c of SAMPLING["pools"] as Json[]) {
    test(`pool ${c["name"] as string}`, async () => {
      const runs = await Promise.all(
        (c["seeds"] as number[]).map((seed) => execute(c["changes"] as Json, c["variant"] as string, seed)),
      );
      if (c["refused"]) {
        assert.throws(() => pool(runs, { bound: c["bound"] as number }), /without a bound/);
        return;
      }
      const result = pool(runs);
      assert.equal(result.verdict, c["verdict"]);
      assert.deepEqual(plain(result)["assurance"] ?? "absent", c["assurance"] === null ? "absent" : c["assurance"]);
    });
  }

  for (const c of SAMPLING["comparisons"] as Json[]) {
    test(`comparison ${c["name"] as string}`, async () => {
      const changes = c["changes"] as Json;
      const change = comparison(await execute(changes, "broken"), await execute(changes, "fixed"));
      assert.deepEqual([change.method, change.verdict, change.paired.verdict], [c["method"], c["verdict"], c["paired"]]);
    });
  }

  test("attrition blocks an improvement but never hides a regression", async () => {
    const changes = { sampling: "scripted", tolerance: null, confidence: null };
    const before = await execute(changes, "broken");
    const later = await execute(changes, "fixed");
    let change = comparison(before, later);
    assert.deepEqual([change.verdict, change.paired.verdict], ["improved", "improved"]);
    // The last treatment of the fixed run never ran.
    const short = new Run(later.name, later.target, later.variant, later.results.slice(0, -1), later.design, later.manifest);
    change = comparison(before, short);
    assert.ok(change.warnings.includes("attrition"));
    assert.deepEqual([change.verdict, change.paired.verdict], ["insufficient", "insufficient"]);
    change = comparison(short, before);
    assert.deepEqual([change.verdict, change.paired.verdict], ["regressed", "regressed"]);
  });
});

describe("sampling.json: a crash on the fault", () => {
  const CRASHES = SAMPLING["crashes"] as Json;
  const template = readFileSync(new URL("../src/report.html", import.meta.url), "utf8");
  const ELIGIBLE = /\nfunction eligible\(run, row\) \{\n[\s\S]*?\n\}\n/.exec(template)?.[0] ?? "";

  /** The case's definition run with the probe acting as side says. */
  function crashing(c: Json, side: "before" | "after"): Promise<Run> {
    const stated = Object.entries({ ...(CRASHES["definition"] as Json), ...(c["changes"] as Json) });
    const plan = Experiment.parse(Object.fromEntries(stated.filter(([, value]) => value !== null)));
    const acts = CRASHES[side] as string;
    const fetch = async (): Promise<number> => 1;
    return run(
      plan,
      async (session: Session) => {
        const act = session.treatment ? acts[session.number - 1] : "p";
        try {
          await session.read("get", fetch);
        } catch (error) {
          if (!(error instanceof Injected) || act === "c") throw error;
        }
        try {
          await session.call("put", fetch);
        } catch (error) {
          if (!(error instanceof Injected)) throw error;
        }
        return { ok: act === "v" ? 0 : 1 };
      },
      { target: "probe", operations: { get: "read", put: "call" } },
    );
  }

  for (const c of CRASHES["cases"] as Json[]) {
    test(`is a failure in v3: ${c["name"] as string}`, async () => {
      const [before, after] = await Promise.all([crashing(c, "before"), crashing(c, "after")]);
      const counts = (r: Run): number[] => [statistics(r).evaluated, statistics(r).failed];
      assert.deepEqual([counts(before), counts(after)], [c["before"], c["after"]]);
      const change = comparison(before, after);
      assert.deepEqual(
        [change.method, change.verdict, change.paired.verdict, change.paired.pairs, change.warnings],
        [c["method"], c["verdict"], c["paired"], c["pairs"], c["warnings"]],
      );
      const document = plain(after.document());
      assert.deepEqual(document["assurance"] ?? null, c["assurance"] ?? null);
      assert.deepEqual(plain(pool([after]))["assurance"] ?? null, c["assurance"] ?? null);
      // A reader recomputes the assurance from the rows and refuses one that differs.
      assert.deepEqual(plain(readDocument(document).document()), document);
      // The HTML report rates the treatments that stats.json evaluates.
      assert.ok(ELIGIBLE, "report.html defines eligible(run, row)");
      for (const side of [before, after]) {
        const record = plain(side.document());
        const shown = runInNewContext(`${ELIGIBLE}\nrun.results.filter((row) => eligible(run, row)).length`, {
          run: record,
        }) as number;
        assert.equal(shown, statistics(side).evaluated);
      }
    });
  }
});

describe("relations.json with the grounded-policy target", () => {
  const source = Experiment.load(join(ROOT, "experiments", "grounded-policy.json"));
  for (const c of RELATIONS["cases"] as Json[]) {
    test(`grounding and exposure are independent: ${c["search"] as string}`, async () => {
      const plan = new Experiment(
        source.name,
        source.target,
        source.hypothesis,
        [new Fault("search", "replace", null, null, null, 10000, 1, 256, 1, null, c["search"] as string)],
        source.checks,
        source.trials,
        source.seed,
        source.maxCalls,
        source.deadlineMs,
        source.apiVersion,
      );
      for (const variant of ["broken", "fixed"]) {
        const [scenario, operations] = builtin(plan.target, variant);
        const result = await run(plan, scenario, { target: plan.target, operations });
        assert.equal(result.results.length, 2 * plan.trials);
        for (const row of result.results.filter((r) => r.arm === "treatment")) {
          assert.deepEqual(row.issues, c[variant]);
          assert.equal(row.metrics.get("delivered"), c["delivered"]);
          if (variant === "fixed") assert.equal(row.metrics.get("citation"), c["citation"]);
          if (c["search"] === "current") assert.equal(row.outcome, "Inconclusive");
        }
        const document = plain(result.document());
        assert.equal(readDocument(document).verdict, result.verdict);
        const forged = plain(document);
        const metrics = ((forged["results"] as Json[])[1] as Json)["metrics"] as Json;
        metrics["delivered"] = c["delivered"] !== 7 ? 7 : 8;
        assert.throws(() => readDocument(forged), ValidationError);
      }
    });
  }
});

describe("the built-in targets", () => {
  test("an unknown target or variant is refused", () => {
    assert.throws(() => builtin("refund.v1", "other"), /registered local target and broken or fixed/);
    assert.throws(() => builtin("refund", "other"), /registered local target and broken or fixed/);
    assert.throws(() => builtin("toString", "fixed"), /registered local target/);
  });
});
