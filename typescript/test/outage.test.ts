/**
 * Outages of failure domains in virtual time (ADR 0030), on the shared
 * vectors in conformance/outage.json.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Fault,
  Injected,
  Receipt,
  ValidationError,
  builtin,
  compareSearches,
  comparison,
  decode,
  explore,
  pool,
  readDocument,
  run,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "outage.json"), "utf8")) as Json;
const BASE = JSON.parse(readFileSync(join(ROOT, VECTORS["base"] as string), "utf8")) as Json;

function plain(value: unknown): Json {
  return JSON.parse(JSON.stringify(value)) as Json;
}

function definition(changes: Json): Json {
  const document = plain(BASE);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) delete document[key];
    else document[key] = plain({ value })["value"];
  }
  return document;
}

function execute(changes: Json, variant: string): Promise<Run> {
  const plan = Experiment.parse(definition(changes));
  const [scenario, operations] = builtin(plan.target, variant);
  return run(plan, scenario, { target: plan.target, operations, variant });
}

const cache = new Map<string, Promise<Run>>();
function vectorRun(name: string): Promise<Run> {
  let found = cache.get(name);
  if (found === undefined) {
    const c = (VECTORS["runs"] as Json[]).find((r) => r["name"] === name) as Json;
    found = execute(c["changes"] as Json, c["variant"] as string);
    cache.set(name, found);
  }
  return found;
}

/** Apply edits as Python does: a removed list item shifts the rest. */
function edit(document: Json, edits: readonly Json[]): Json {
  for (const change of edits) {
    const path = change["path"] as (string | number)[];
    let node = document as Record<string | number, unknown>;
    for (const key of path.slice(0, -1)) node = node[key] as Record<string | number, unknown>;
    const last = path[path.length - 1] as string | number;
    if (change["remove"]) {
      if (Array.isArray(node)) node.splice(last as number, 1);
      else delete node[last];
    } else {
      node[last] = plain({ value: change["value"] })["value"];
    }
  }
  return document;
}

const OPS = { read: "read", other: "read" } as const;
const DOMAINS = { store: ["read"] };

function clockPlan(faults: Json[], domains: Json | null, extra: Json = {}): Experiment {
  return Experiment.parse({
    apiVersion: "perturb.dev/v3alpha1",
    name: "clock",
    target: "clock",
    hypothesis: "The clock behaves as the contract says.",
    trials: 1,
    seed: 1,
    faults,
    checks: [{ kind: "require", event: "done" }],
    ...(domains ? { domains } : {}),
    ...extra,
  });
}

function go(plan: Experiment, scenario: Scenario, stop?: () => boolean): Promise<Run> {
  return run(plan, scenario, { target: "clock", operations: OPS, ...(stop ? { stop } : {}) });
}

function value(s: Session, name = "read"): Promise<string> {
  return s.read(name, async () => "ok");
}

function injected(error: unknown): void {
  if (!(error instanceof Injected)) throw error;
}

function metrics(result: Run): Json[] {
  return result.results.map((row) => Object.fromEntries(row.metrics));
}

describe("outage.json", () => {
  for (const c of VECTORS["definitions"] as Json[]) {
    test(`definition ${c["name"] as string}`, () => {
      const plan = Experiment.parse(definition(c["changes"] as Json));
      const canonical = plan.definition();
      const expected = c["canonical"] as Json;
      assert.deepEqual(canonical["faults"], expected["faults"]);
      assert.deepEqual(canonical["domains"], expected["domains"]);
      // The domains follow the ordinal order of their names, whatever order the
      // definition gives them (#56).
      assert.deepEqual(Object.keys(canonical["domains"] as Json), Object.keys(expected["domains"] as Json));
      // The domains close the canonical definition.
      assert.equal(Object.keys(canonical).at(-1), "domains");
      assert.deepEqual(Experiment.parse(canonical), plan);
      assert.ok(plan.timed);
    });
  }

  for (const c of VECTORS["invalid"] as Json[]) {
    test(`invalid ${c["name"] as string}`, () => {
      assert.throws(() => Experiment.parse(definition(c["changes"] as Json)), ValidationError);
    });
  }

  for (const c of VECTORS["unrunnable"] as Json[]) {
    test(`unrunnable ${c["name"] as string}`, async () => {
      await assert.rejects(execute(c["changes"] as Json, "broken"), (error: unknown) => {
        assert.ok(error instanceof ValidationError);
        assert.match(error.message, /ledger/);
        return true;
      });
    });
  }

  for (const c of VECTORS["runs"] as Json[]) {
    test(`run ${c["name"] as string}`, async () => {
      const result = await vectorRun(c["name"] as string);
      assert.equal(result.verdict, c["verdict"]);
      const expected = c["treatment"] as Json;
      const treatments = result.results.filter((r) => r.arm === "treatment");
      assert.equal(treatments.length, result.design.trials);
      for (const row of treatments) {
        assert.deepEqual(
          [row.outcome, [...row.issues], Object.fromEntries(row.metrics)],
          [expected["outcome"], expected["issues"], expected["metrics"]],
        );
        const transitions = row.events.filter((e) => e.kind === "outage" || e.kind === "release");
        assert.deepEqual(
          transitions.map((e) => [e.seq, e.kind, e.rule, e.time]),
          c["transitions"],
        );
        for (const e of transitions) {
          assert.equal(e.agent, "perturb");
          assert.equal(e.name, result.design.faults[e.rule - 1]?.domain);
        }
        const struck = row.events.filter((e) => e.kind === "inject" && e.name === "outage");
        assert.equal(struck.length, c["struck"]);
      }
      const timed = result.design.timed;
      for (const row of result.results) {
        // Every event of a timed record has a time, and it never runs backwards.
        const times = row.events.map((e) => e.time);
        assert.ok(times.every((t) => (t !== null) === timed));
        if (timed) assert.deepEqual(times, [...times].sort((a, b) => (a as number) - (b as number)));
        if (row.arm === "control") {
          assert.ok(!row.events.some((e) => e.kind === "outage" || e.kind === "release"));
        }
      }
      const document = plain(result.document());
      assert.deepEqual(plain(readDocument(plain(document)).document()), document);
    });
  }

  test("an outage fails what independent rules pass", async () => {
    // The exit test: the broken agent refunds twice through a thirty-second
    // outage; the fixed one reconciles from the status once payments return.
    const [broken, fixed] = await Promise.all([vectorRun("broken"), vectorRun("fixed")]);
    assert.deepEqual([broken.verdict, fixed.verdict], ["violation", "passed"]);
    // Negative control: independent per-call rules cannot hold both operations
    // down together, and the same broken agent passes.
    assert.equal((await vectorRun("v1-broken")).verdict, "passed");
    for (const variant of ["broken", "fixed"]) {
      const plan = Experiment.load(join(ROOT, "experiments", "domains", "reconcile-v1.json"));
      const [scenario, operations] = builtin(plan.target, variant);
      const result = await run(plan, scenario, { target: plan.target, operations, variant });
      assert.equal(result.verdict, "passed");
    }
  });

  for (const c of VECTORS["forgeries"] as Json[]) {
    test(`forgery ${c["name"] as string}`, async () => {
      const document = edit(plain((await vectorRun(c["run"] as string)).document()), c["edits"] as Json[]);
      assert.throws(() => readDocument(document), ValidationError, `accepted ${c["name"] as string}`);
    });
  }

  const CLOCK = VECTORS["clock"] as Json;
  const clockRuns = new Map<string, Promise<Json>>();
  const clockRun = (name: string): Promise<Json> => {
    let found = clockRuns.get(name);
    if (found === undefined) {
      const c = (CLOCK["runs"] as Json[]).find((r) => r["name"] === name) as Json;
      const plan = Experiment.parse({ ...(CLOCK["definition"] as Json), ...(c["changes"] as Json) });
      const script = c["script"] as [string, string | number][];
      const host: Scenario = async (s) => {
        let calls = 0;
        for (const [step, argument] of script) {
          if (step === "sleep") {
            await s.clock.sleep(argument as number);
            continue;
          }
          calls += 1;
          try {
            if (step === "call") await s.call(argument as string, async () => "ok");
            else await s.write(argument as string, async () => new Receipt(true, true));
          } catch (error) {
            injected(error);
          }
        }
        return { calls };
      };
      found = run(plan, host, {
        target: plan.target,
        operations: CLOCK["operations"] as Record<string, "read" | "write" | "call">,
      }).then((result) => plain(result.document()));
      clockRuns.set(name, found);
    }
    return found;
  };

  for (const c of CLOCK["runs"] as Json[]) {
    test(`clock ${c["name"] as string}`, async () => {
      // A delay that reaches the limit, and a release due at it, are recorded;
      // one past it aborts the arm at the delay; a response_loss keeps its
      // commit's time even when time passes afterwards (#61).
      const document = await clockRun(c["name"] as string);
      assert.deepEqual([document["verdict"], document["results"]], [c["verdict"], c["results"]]);
      assert.equal(readDocument(plain(document)).verdict, c["verdict"]);
    });
  }

  for (const c of CLOCK["forgeries"] as Json[]) {
    test(`clock forgery ${c["name"] as string}`, async () => {
      const document = edit(plain(await clockRun(c["run"] as string)), c["edits"] as Json[]);
      assert.throws(() => readDocument(document), ValidationError, `accepted ${c["name"] as string}`);
    });
  }

  test("entries are checked in the order they were written, as Python checks them", async () => {
    // JavaScript lists index-like keys first; the messages are Python's for these texts.
    const plan = JSON.stringify(definition({ domains: null })).replace(
      /}$/,
      ',"domains":{"payments":["issue_refund","issue_refund"],"7":["notify"]}}',
    );
    assert.throws(() => Experiment.parse(decode(plan)), /^ValidationError: Domain 'payments' names an operation twice$/);
    const record = JSON.stringify((await vectorRun("fixed")).document());
    const metrics = record.replace(/"metrics":\{[^}]*\}/, '"metrics":{"refunds":-1,"7":0}');
    assert.throws(() => readDocument(decode(metrics)), /^ValidationError: Expected an integer from 0 to 1000000$/);
    const manifest = record.replace('"manifest":{', '"manifest":{"host":5,"7":"x",');
    assert.throws(() => readDocument(decode(manifest)), /^ValidationError: Expected 1\.\.128 printable ASCII characters$/);
  });
});

describe("the virtual clock", () => {
  test("a delay advances virtual time without waiting", async () => {
    const workload: Scenario = async (s) => {
      await value(s);
      s.mark("done");
      return { now: s.clock.now };
    };
    const began = performance.now();
    const result = await go(clockPlan([{ kind: "delay", operation: "read", ms: 50000 }], DOMAINS), workload);
    assert.ok(performance.now() - began < 10000);
    const treatment = result.results[1];
    assert.deepEqual(Object.fromEntries(treatment?.metrics ?? []), { now: 50000 });
    assert.deepEqual(treatment?.events.map((e) => e.time), [0, 0, 50000]);
    assert.deepEqual(metrics(result)[0], { now: 0 });
    // Without domains the clock still advances, but the delay waits in real
    // time and no event records the clock.
    const start = performance.now();
    const untimed = await go(clockPlan([{ kind: "delay", operation: "read", ms: 200 }], null), workload);
    // Node fires a timer no earlier than its delay, to the millisecond.
    assert.ok(performance.now() - start >= 199);
    assert.deepEqual(metrics(untimed)[1], { now: 200 });
    assert.ok(untimed.results[1]?.events.every((e) => e.time === null));
  });

  test("waits release timed outages on the way", async () => {
    const workload: Scenario = async (s) => {
      let failures = 0;
      for (;;) {
        try {
          await value(s);
          break;
        } catch (error) {
          injected(error);
          failures += 1;
          await s.clock.sleep(400);
        }
      }
      s.mark("done");
      return { failures, now: s.clock.now };
    };
    const result = await go(clockPlan([{ kind: "outage", domain: "store", ms: 1000 }], DOMAINS), workload);
    const treatment = result.results[1];
    assert.deepEqual(metrics(result)[1], { failures: 3, now: 1200 });
    const release = treatment?.events.find((e) => e.kind === "release");
    // Recorded when the clock passed it, during the wait from 800 to 1200.
    assert.equal(release?.time, 1000);
    assert.equal(treatment?.events[release?.seq ?? 0]?.time, 1200);
  });

  const defects: [string, Scenario][] = [
    [
      "a gather member waits",
      async (s) => {
        await s.gather(async () => {
          await s.clock.sleep(1);
        });
        return {};
      },
    ],
    [
      "a spawned task waits",
      async (s) => {
        await s.spawn(async () => {
          await s.clock.sleep(1);
        });
        return {};
      },
    ],
    [
      "the scenario waits beside a running task",
      async (s) => {
        const task = s.spawn(() => new Promise<void>((resolve) => setTimeout(resolve, 50)));
        await s.clock.sleep(1);
        await task;
        return {};
      },
    ],
    [
      "a wait past a day",
      async (s) => {
        await s.clock.sleep(86_400_001);
        return {};
      },
    ],
    [
      "a negative wait",
      async (s) => {
        await s.clock.sleep(-1);
        return {};
      },
    ],
    [
      "a wait of true",
      async (s) => {
        await s.clock.sleep(true as unknown as number);
        return {};
      },
    ],
    [
      "a fractional wait",
      async (s) => {
        await s.clock.sleep(1.5);
        return {};
      },
    ],
  ];
  for (const [name, workload] of defects) {
    test(`a wait that timing could reorder is a host defect: ${name}`, async () => {
      const result = await go(clockPlan([{ kind: "fail", operation: "read" }], DOMAINS), workload);
      for (const row of result.results) {
        assert.deepEqual([row.outcome, [...row.issues]], ["Infrastructure Error", ["infrastructure"]]);
      }
    });
  }

  test("a wait inside an operation is allowed", async () => {
    const workload: Scenario = async (s) => {
      const member = (): Promise<string> =>
        s.read("read", async () => {
          await s.clock.sleep(700);
          return "ok";
        });
      await s.gather(member, member);
      s.mark("done");
      return { now: s.clock.now };
    };
    const result = await go(clockPlan([{ kind: "fail", operation: "other" }], DOMAINS), workload);
    assert.deepEqual(metrics(result), [{ now: 1400 }, { now: 1400 }]);
  });

  test("a release alone does not apply a deferral", async () => {
    // The read that deferred first resumes when the write defers too, and its
    // operation waits past the outage's end: the write's deferral saw only that
    // release, which counts through no mark or call.
    const plan = Experiment.parse({
      apiVersion: "perturb.dev/v3alpha1",
      name: "clock",
      target: "clock",
      hypothesis: "h",
      trials: 1,
      seed: 1,
      faults: [
        { kind: "outage", domain: "store", ms: 500 },
        { kind: "defer", operation: "slow", invocation: 1 },
        { kind: "defer", operation: "save", invocation: 1 },
      ],
      checks: [{ kind: "require", event: "done" }],
      domains: { store: ["other"] },
    });
    const workload: Scenario = async (s) => {
      await s.gather<unknown>(
        () =>
          s.read("slow", async () => {
            await s.clock.sleep(1000);
            return "ok";
          }),
        () => s.write("save", async () => new Receipt(true, true)),
      );
      s.mark("done");
      return { now: s.clock.now };
    };
    const result = await run(plan, workload, {
      target: "clock",
      operations: { slow: "read", save: "write", other: "read" },
    });
    const treatment = result.results[1];
    assert.deepEqual([treatment?.outcome, [...(treatment?.issues ?? [])]], [
      "Not Exercised",
      ["miss-1", "unexposed-3"],
    ]);
    // As Python records it.
    assert.deepEqual(
      treatment?.events.map((e) => [e.seq, e.kind, e.name, e.rule, e.call, e.stop, e.exposure, e.time]),
      [
        [1, "outage", "store", 1, 0, null, null, 0],
        [2, "call", "slow", 0, 0, null, null, 0],
        [3, "inject", "defer", 2, 2, false, "applied", 0],
        [4, "call", "save", 0, 0, null, null, 0],
        [5, "inject", "defer", 3, 4, false, "ineffective", 0],
        [6, "release", "store", 1, 0, null, null, 500],
        [7, "commit", "save", 0, 4, null, null, 1000],
        [8, "mark", "done", 0, 0, null, null, 1000],
      ],
    );
    const document = plain(result.document());
    assert.deepEqual(plain(readDocument(plain(document)).document()), document);
  });

  test("the clock stops the arm past a day", async () => {
    const workload: Scenario = async (s) => {
      for (let n = 0; n < 2; n += 1) await s.clock.sleep(50_000_000);
      s.mark("done");
      return {};
    };
    const result = await go(clockPlan([{ kind: "fail", operation: "read" }], DOMAINS), workload);
    for (const row of result.results) {
      assert.deepEqual([row.outcome, [...row.issues]], ["Aborted", ["aborted"]]);
    }
  });

  test("stop and deadline end an arm inside an outage", async () => {
    const asked = { stop: false };
    const stuck: Scenario = async (s) => {
      let failures = 0;
      for (;;) {
        try {
          await value(s);
          s.mark("done");
          return {};
        } catch (error) {
          injected(error);
          failures += 1;
          asked.stop = failures === 3;
          await new Promise((resolve) => setTimeout(resolve, 10));
        }
      }
    };
    const outage = [{ kind: "outage", domain: "store" }];
    // The deadline is real time and also binds the control arm, so it leaves a
    // busy machine room; at 10 ms a failure the treatment stays under max_calls.
    const deadline = await go(clockPlan(outage, DOMAINS, { deadline_ms: 1000, max_calls: 256 }), stuck);
    // The deadline can end that treatment just after its third failure, on a
    // busy machine, and leave the flag set.
    asked.stop = false;
    const stopped = await go(clockPlan(outage, DOMAINS), stuck, () => asked.stop);
    for (const [result, issue, calls] of [
      [deadline, "deadline", null],
      [stopped, "aborted", 3],
    ] as const) {
      const control = result.results[0];
      assert.deepEqual([control?.outcome, [...(control?.issues ?? [])]], ["Passed", []], issue);
      const treatment = result.results[1];
      assert.deepEqual([treatment?.outcome, [...(treatment?.issues ?? [])]], ["Aborted", [issue]]);
      // The outage is still down when the arm ends; nothing releases it.
      assert.equal(treatment?.events.find((e) => e.rule)?.kind, "outage");
      assert.ok(!treatment?.events.some((e) => e.kind === "release"));
      if (calls !== null) assert.equal(treatment?.events.filter((e) => e.kind === "call").length, calls);
      const document = plain(result.document());
      assert.deepEqual(plain(readDocument(plain(document)).document()), document);
    }
  });
});

function search(changes: Json): ReturnType<typeof explore> {
  const plan = Experiment.parse(definition(changes));
  const [scenario, operations] = builtin(plan.target, "fixed");
  return explore(plan, scenario, { target: plan.target, operations, variant: "fixed", depth: 1 });
}

// #76: a search takes the definition's outage down from each call into its
// domain, with the rule's duration and limit, and places none when the
// definition names none.
test("a search places the definition's outage from each call into its domain", async () => {
  const plan = Experiment.parse(definition({}));
  const result = await search({});
  const outages = result.candidates.flatMap((c) => c.faults.filter((f) => f.kind === "outage"));
  const s = plan.faults.find((f) => f.kind === "outage") as Fault;
  // The control calls issue_refund and then notify; only the first is in payments.
  const expected = new Fault(
    "",
    "outage",
    s.agent,
    s.after,
    s.invocation,
    s.chance,
    1,
    s.end,
    s.limit,
    s.ms,
    s.value,
    s.domain,
    s.until,
  );
  assert.deepEqual(outages, [expected]);
  const faults = (BASE["faults"] as Json[]).filter((f) => f["kind"] !== "outage");
  const placed = (await search({ faults })).candidates.flatMap((c) => c.faults);
  assert.ok(placed.length > 0);
  assert.ok(placed.every((f) => f.kind !== "outage"));
});

// compare, pool and compare-search take two definitions that differ only in
// the order of their domains as one executable design, and refuse other
// members or another order of the faults (#56).
for (const c of VECTORS["designs"] as Json[]) {
  test(`design ${c["name"] as string}`, async () => {
    const before = await execute(c["before"] as Json, "fixed");
    const after = await execute(c["after"] as Json, "fixed");
    const first = await search(c["before"] as Json);
    const second = await search(c["after"] as Json);
    const actions = [() => comparison(before, after), () => pool([before, after]), () => compareSearches(first, second)];
    if (c["same"] === true) {
      // One executable design writes one record.
      assert.equal(JSON.stringify(before.document()), JSON.stringify(after.document()));
      for (const action of actions) action();
    } else {
      for (const action of actions) assert.throws(action, /same executable experiment/);
    }
  });
}
