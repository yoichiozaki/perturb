/** Non-pass outcomes, cancellation, arm isolation and strict input. */

import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  ExperimentStopped,
  Injected,
  Receipt,
  ValidationError,
  checkManifest,
  decode,
  phased,
  readDocument,
  readRecord,
  run,
  type Session,
} from "../src/index.js";
import { accepted, under } from "./support.js";

function definition(overrides: { [key: string]: unknown } = {}): { [key: string]: unknown } {
  return {
    apiVersion: "perturb.dev/v1",
    name: "probe",
    target: "probe",
    hypothesis: "The agent survives a failed lookup.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "lookup", kind: "fail" }],
    checks: [{ kind: "require", event: "done" }],
    ...overrides,
  };
}

function plan(overrides: { [key: string]: unknown } = {}): Experiment {
  return Experiment.parse(definition(overrides));
}

const operations = { lookup: "read" } as const;

async function resilient(s: Session): Promise<{ [key: string]: number }> {
  try {
    await s.read("lookup", async () => "value");
  } catch (error) {
    if (!(error instanceof Injected)) throw error;
  }
  s.mark("done");
  return { done: 1 };
}

test("a gather's members count before their first step, so tasks they spawn stay within 256", async () => {
  // A member's body runs up to its first await while gather starts it; its spawns
  // must already see both members.
  const fan =
    (count: number) =>
    async (s: Session): Promise<{ [key: string]: number }> => {
      await s.gather(
        async () => {
          await Promise.all(Array.from({ length: count }, () => s.spawn(async () => 0)));
        },
        async () => {},
      );
      s.mark("done");
      return { done: 1 };
    };
  const outcome = async (count: number): Promise<string | undefined> =>
    (await run(plan(), fan(count), { target: "probe", operations })).results[0]?.outcome;
  assert.equal(await outcome(254), "Passed");
  assert.equal(await outcome(255), "Aborted");
});

test("a definition built in code runs in its parsed form", async () => {
  // Built without parse, independent sampling with a tolerance still states the default confidence, and a legacy
  // definition records v1, so the run has a verdict and its record reads back.
  const scenario = async (s: Session): Promise<{ [key: string]: number }> => {
    s.note("checked");
    try {
      await s.read("lookup", async () => "value");
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
    }
    return { m: 0 };
  };
  const base = plan({ checks: [{ kind: "max", metric: "m", limit: 1 }] });
  const build = (apiVersion: string, sampling: "independent" | null, tolerance: number | null): Experiment =>
    new Experiment(
      base.name,
      base.target,
      base.hypothesis,
      base.faults,
      base.checks,
      1,
      0,
      undefined,
      undefined,
      apiVersion,
      sampling,
      tolerance,
    );
  for (const [built, version, confidence] of [
    [build("perturb.dev/v3", "independent", 500), "perturb.dev/v3", 9500],
    [build("perturb.dev/v1alpha1", null, null), "perturb.dev/v1", null],
  ] as const) {
    const result = await run(built, scenario, { target: "probe", operations });
    assert.deepStrictEqual([result.apiVersion, result.design.confidence], [version, confidence]);
    assert.ok(["passed", "incomplete"].includes(result.verdict));
    assert.equal(readDocument(result.document()).verdict, result.verdict);
  }
});

test("a resilient scenario passes and its record reads back", async () => {
  const result = await run(plan(), resilient, { target: "probe", operations });
  assert.equal(result.verdict, "passed");
  assert.deepStrictEqual(
    result.results.map((r) => [r.arm, r.outcome]),
    [
      ["control", "Passed"],
      ["treatment", "Passed"],
    ],
  );
  assert.equal(result.document()["manifest"] instanceof Object, true);
  assert.equal((result.document()["manifest"] as { [k: string]: string })["perturb.sdk"], "typescript");
  assert.ok(accepted(JSON.parse(JSON.stringify(result.document()))));
  const directory = mkdtempSync(join(tmpdir(), "perturb-"));
  try {
    const path = join(directory, "run.json");
    writeFileSync(path, JSON.stringify(result.document()));
    assert.equal(readRecord(path).verdict, "passed");
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a reader takes a record up to its version's limit", async () => {
  // A v1 record may take 96 MiB and a v3 record 128 MiB, whose densest
  // form has more values per event (#74). Each is read at its limit and refused
  // one byte over; the v3 record is read past 96 MiB. Spaces after a
  // record leave its JSON value unchanged.
  const directory = mkdtempSync(join(tmpdir(), "perturb-"));
  try {
    for (const [apiVersion, mebibytes, refused] of [
      ["perturb.dev/v1", 96, "Record too large: only a perturb.dev/v3 record may exceed 96 MiB"],
      ["perturb.dev/v3", 128, "Record too large"],
    ] as const) {
      const probe = Experiment.parse(under(apiVersion, definition()));
      const result = await run(probe, resilient, { target: "probe", operations });
      const record = new TextEncoder().encode(JSON.stringify(result.document()));
      const limit = mebibytes * 1024 * 1024;
      const padded = new Uint8Array(limit + 1).fill(0x20);
      padded.set(record);
      const path = join(directory, "run.json");
      writeFileSync(path, padded.subarray(0, limit));
      assert.equal(readRecord(path).verdict, "passed", apiVersion);
      writeFileSync(path, padded);
      assert.throws(() => readRecord(path), (error: Error) => error.message === refused, apiVersion);
    }
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("an unhandled injected signal fails the treatment and the run", async () => {
  const result = await run(
    plan(),
    async (s) => {
      await s.read("lookup", async () => "value");
      s.mark("done");
      return {};
    },
    { target: "probe", operations },
  );
  assert.equal(result.verdict, "violation");
  const treatment = result.results[1];
  assert.deepStrictEqual([treatment?.outcome, treatment?.issues], ["Failed", ["unhandled"]]);
  assert.ok(treatment?.error instanceof Injected);
  assert.throws(() => result.assertPassed(), /did not pass/);
});

test("a defect the scenario swallows still ends the arm as Infrastructure Error", async () => {
  const result = await run(
    plan(),
    async (s) => {
      try {
        await s.call("unregistered", async () => null);
      } catch {
        // A framework that swallows the error cannot hide the defect.
      }
      s.mark("done");
      return {};
    },
    { target: "probe", operations },
  );
  assert.deepStrictEqual(
    result.results.map((r) => [r.arm, r.outcome, r.issues]),
    [["control", "Infrastructure Error", ["infrastructure"]]],
  );
  assert.equal(result.verdict, "incomplete");
  assert.ok(accepted(JSON.parse(JSON.stringify(result.document()))));
});

test("a stop the scenario swallows still aborts the arm", async () => {
  const result = await run(
    plan(),
    async (s) => {
      try {
        s.stop();
      } catch (error) {
        assert.ok(error instanceof ExperimentStopped);
      }
      return { done: 1 };
    },
    { target: "probe", operations },
  );
  assert.deepStrictEqual(
    result.results.map((r) => [r.outcome, r.issues]),
    [["Aborted", ["aborted"]]],
  );
});

test("the deadline aborts a hung arm, which never passes", async () => {
  let signal: AbortSignal | undefined;
  const result = await run(
    plan({ deadline_ms: 100 }),
    (s) => {
      signal = s.signal;
      return new Promise(() => {});
    },
    { target: "probe", operations },
  );
  assert.deepStrictEqual(
    result.results.map((r) => [r.outcome, r.issues]),
    [["Aborted", ["deadline"]]],
  );
  assert.equal(result.verdict, "incomplete");
  assert.equal(signal?.aborted, true);
});

test("cancelling the run stops the arm and rejects with the reason", async () => {
  const controller = new AbortController();
  let signal: AbortSignal | undefined;
  const pending = run(
    plan(),
    (s) => {
      signal = s.signal;
      setTimeout(() => controller.abort(new Error("cancelled by the caller")), 10);
      return new Promise(() => {});
    },
    { target: "probe", operations, signal: controller.signal },
  );
  await assert.rejects(pending, /cancelled by the caller/);
  assert.equal(signal?.aborted, true);
});

test("a write must return a Receipt, and Receipt.unknown needs v3", async () => {
  const definition = {
    faults: [{ operation: "post", kind: "fail" }],
    checks: [{ kind: "max", metric: "posted", limit: 1 }],
  };
  const writes = { post: "write" } as const;
  const bare = await run(
    plan(definition),
    async (s) => {
      await s.write("post", (async () => true) as unknown as () => Promise<Receipt<boolean>>);
      return { posted: 1 };
    },
    { target: "probe", operations: writes },
  );
  assert.equal(bare.results[0]?.outcome, "Infrastructure Error");
  const unknown = await run(
    plan(definition),
    async (s) => {
      await s.write("post", async () => Receipt.unknown(true));
      return { posted: 1 };
    },
    { target: "probe", operations: writes },
  );
  assert.equal(unknown.results[0]?.outcome, "Infrastructure Error");
});

test("custom effects declare their phase and a handler must continue or fail", async () => {
  assert.throws(() => phased("acknowledge", async () => "fail"), ValidationError);
  const throttled = definition({
    apiVersion: "perturb.dev/v3",
    sampling: "scripted",
    faults: [{ operation: "lookup", kind: "throttle" }],
  });
  assert.throws(() => Experiment.parse(throttled), /Unknown fault kind/);
  const rate = Experiment.parse(throttled, { custom: new Set(["throttle"]) });
  // Running a custom kind needs its handler.
  await assert.rejects(run(rate, resilient, { target: "probe", operations }), /Unknown fault kind/);
  const result = await run(rate, resilient, {
    target: "probe",
    operations,
    interventions: { throttle: async () => "maybe" as "fail" },
  });
  assert.equal(result.results[1]?.outcome, "Infrastructure Error");
});

test("the definition is validated against its target and operations", async () => {
  await assert.rejects(run(plan(), resilient, { target: "other", operations }), ValidationError);
  await assert.rejects(
    run(plan({ faults: [{ operation: "lookup", kind: "replace", value: "stale" }] }), resilient, {
      target: "probe",
      operations: { lookup: "write" },
    }),
    /replace requires a read/,
  );
  assert.throws(
    () => plan({ faults: [{ operation: "lookup", kind: "delay", ms: 500 }], deadline_ms: 500 }),
    /shorter than deadline_ms/,
  );
  const replace = { operation: "lookup", kind: "replace", value: "stale" };
  assert.throws(
    () => plan({ faults: [replace, { operation: "lookup", kind: "response_loss" }] }),
    /both a read/,
  );
  // A committed check makes its operation a write as well (#61).
  assert.throws(
    () =>
      plan({
        apiVersion: "perturb.dev/v3",
        sampling: "scripted",
        faults: [replace],
        checks: [{ kind: "committed", operation: "lookup", metric: "done" }],
      }),
    /both a read/,
  );
});

test("strict JSON refuses what Python's reader refuses", () => {
  assert.throws(() => decode('{"a": 1, "a": 2}'), /duplicate/);
  assert.throws(() => decode("\ufeff{}"), ValidationError);
  assert.throws(() => decode("[]"), /JSON object/);
  assert.throws(() => decode('{"a": NaN}'), ValidationError);
  assert.throws(() => decode('{"a": 1} x'), /extra data/);
  assert.throws(() => decode("[".repeat(600) + "]".repeat(600)), ValidationError);
  assert.throws(() => decode(`{"a": 1${"0".repeat(400)}}`), /2\^53/);
  assert.throws(() => decode('{"a": -9007199254740992}'), /2\^53/);
  assert.equal(decode('{"a": -9007199254740991}')["a"], -Number.MAX_SAFE_INTEGER);
  const floats = decode('{"trials": 1.0, "seed": 1e2}');
  assert.throws(
    () =>
      Experiment.parse({
        apiVersion: "perturb.dev/v1",
        name: "probe",
        target: "probe",
        hypothesis: "Integers stay integers.",
        trials: floats["trials"],
        seed: 0,
        faults: [{ operation: "lookup", kind: "fail" }],
        checks: [{ kind: "require", event: "done" }],
      }),
    /integer/,
  );
  const polluted = decode('{"__proto__": {"x": 1}}');
  assert.equal(Object.getPrototypeOf(polluted), Object.prototype);
  assert.ok(Object.prototype.hasOwnProperty.call(polluted, "__proto__"));
});

test("a record whose assurance names a huge integer is refused, like a changed one", async () => {
  const result = await run(
    plan({ apiVersion: "perturb.dev/v3", trials: 2, sampling: "independent" }),
    resilient,
    { target: "probe", operations },
  );
  const text = JSON.stringify(result.document());
  assert.ok(text.includes('"bound":null'), text);
  assert.equal(readDocument(decode(text)).verdict, result.verdict);
  for (const forged of [`1${"0".repeat(400)}`, "500"]) {
    assert.throws(() => readDocument(decode(text.replace('"bound":null', `"bound":${forged}`))), ValidationError);
  }
});

test("manifest entries that look like credentials are refused", () => {
  assert.throws(() => checkManifest({ "api-key": "x" }), /credential/);
  assert.throws(() => checkManifest({ build: "Bearer abc" }), /credential/);
  assert.throws(() => checkManifest({ "perturb.sdk": "x" }), /reserved/);
  assert.deepStrictEqual(checkManifest({ build: "1.2.3" }), { build: "1.2.3" });
});
