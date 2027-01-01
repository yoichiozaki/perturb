/**
 * The shared engine vectors: v3 attempt evidence, every ordered fault
 * pair, commit binding in v1, and the records earlier releases wrote.
 */

import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import {
  Experiment,
  Injected,
  LEGACY,
  Receipt,
  V3,
  VERSION,
  readDocument,
  readExploration,
  readRecord,
  run,
  type Capability,
  type Exploration,
  type Intervention,
  type Run,
  type Session,
} from "../src/index.js";
import { canonicalJson } from "../src/model.js";
import { readExplorationDocument } from "../src/reader.js";
import { ROOT, accepted, under } from "./support.js";

type Json = { [key: string]: unknown };

function load(...parts: string[]): Json {
  return JSON.parse(readFileSync(join(ROOT, ...parts), "utf8")) as Json;
}

function plain(document: Json): Json {
  return JSON.parse(JSON.stringify(document)) as Json;
}

class Gateway extends Error {}

/**
 * Two writers in one gather; each posting records the attempt that made it.
 * A writer in unknown cannot tell whether it posted, and one in failed throws
 * the gateway's error after its posting or its refusal; with any, the workload
 * counts the gateway errors that reached the writers.
 */
function ledger(
  commits: ReadonlySet<number>,
  unknown: ReadonlySet<number> = new Set(),
  first = true,
  failed: ReadonlySet<number> = new Set(),
) {
  return async (s: Session) => {
    const postings: number[] = [];
    let errors = 0;
    const attempt = async (n: number): Promise<void> => {
      try {
        await s.write(
          "post",
          async () => {
            const committed = unknown.has(n) ? null : commits.has(n);
            if (committed !== false) postings.push(s.attempt as number);
            if (failed.has(n)) return Receipt.failed<boolean>(new Gateway("502"), committed);
            return new Receipt(committed !== false, committed);
          },
          { agent: "worker" },
        );
      } catch (error) {
        if (error instanceof Gateway) errors += 1;
        else if (!(error instanceof Injected)) throw error;
      }
    };
    await s.gather(
      () => attempt(1),
      () => attempt(2),
    );
    const counted = failed.size > 0 ? { errors } : {};
    return first
      ? { postings: postings.length, first: postings[0] ?? 0, ...counted }
      : { postings: postings.length, ...counted };
  };
}

async function execute(
  definition: Json,
  commits: number[],
  effect: string | null,
  unknown: number[] = [],
  failed: number[] = [],
): Promise<Json> {
  const throttle: Intervention = async () => {
    if (effect === "raise") throw new Error("the throttle handler failed");
    return effect as "continue" | "fail";
  };
  const plan = Experiment.parse(definition, { custom: new Set(effect ? ["throttle"] : []) });
  const result = await run(plan, ledger(new Set(commits), new Set(unknown), true, new Set(failed)), {
    target: "ledger",
    operations: { post: "write" },
    ...(effect ? { interventions: { throttle } } : {}),
  });
  return plain(result.document());
}

describe("v3 attempt evidence (attempts.json)", () => {
  const cases = (load("conformance", "attempts.json")["cases"] as Json[]);
  for (const c of cases.filter((c) => c["valid"])) {
    test(`the runtime writes the shared record: ${c["name"]}`, async () => {
      const definition = c["definition"] as Json;
      const record = c["record"] as Json;
      const unknown = (c["unknown"] as number[] | undefined) ?? [];
      const failed = (c["failed"] as number[] | undefined) ?? [];
      const document = await execute(definition, c["commits"] as number[], c["handler"] as string | null, unknown, failed);
      assert.equal(document["apiVersion"], V3);
      assert.deepStrictEqual(document["design"], record["design"]);
      assert.deepStrictEqual(document["results"], record["results"]);
      assert.equal(readDocument(record).apiVersion, V3);
      // Negative control: the same definition under v1 loses a reply past the
      // rule's limit or writes a record its own reader refuses.
      const checks = (definition["checks"] as Json[]).filter((k) => k["kind"] !== "committed");
      const old = await execute(
        under(VERSION, { ...definition, checks }),
        c["commits"] as number[],
        c["handler"] as string | null,
        unknown,
        failed,
      );
      const rows = old["results"] as Json[];
      const last = rows[rows.length - 1] as Json;
      const losses = (last["events"] as Json[]).filter((e) => e["name"] === "response_loss").length;
      const v1 = c["v1"] as Json;
      assert.deepStrictEqual(
        [losses, accepted(old), last["outcome"]],
        [v1["losses"], v1["accepted"], v1["outcome"]],
      );
    });
  }
  for (const c of cases.filter((c) => !c["valid"])) {
    test(`the reader refuses forged attempts: ${c["name"]}`, () => {
      assert.ok(!accepted(c["record"]));
    });
  }

  /**
   * A gather member's call is deferred and delayed; meanwhile a spawned task
   * queues a call of its own. With two members the other member waits for its
   * turn until the deferred call lets it go first.
   */
  async function alone(members: number): Promise<Json> {
    const base = cases.find((c) => c["valid"])!["definition"] as Json;
    const plan = Experiment.parse({
      ...base,
      faults: [
        { operation: "hold", kind: "defer", agent: "member" },
        { operation: "hold", kind: "delay", ms: 200, agent: "member" },
      ],
      checks: [{ kind: "max", metric: "postings", limit: 3 }],
    });
    const workload = async (s: Session) => {
      const order: string[] = [];
      const effect = (name: string) => async () => {
        order.push(name);
        return new Receipt(true, true);
      };
      const child = s.spawn(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
        await s.write("post", effect("post"), { agent: "child" });
      });
      await s.gather(
        () => s.write("hold", effect("hold"), { agent: "member" }),
        ...Array.from({ length: members - 1 }, () => () =>
          s.write("other", effect("other"), { agent: "other" }),
        ),
      );
      await child;
      return { postings: order.length, first: order.indexOf("hold") + 1 };
    };
    const result = await run(plan, workload, {
      target: "ledger",
      operations: { hold: "write", post: "write", other: "write" },
    });
    return plain(result.document());
  }

  test("a deferral with no member to go first keeps its call whole", async () => {
    // R-GATHER-2 (#106): in a gather of one no other member can go first, so
    // the deferred call keeps the lock and the spawned call waits for it; the
    // deferral changes nothing and is ineffective.
    const trace = (document: Json) =>
      ((document["results"] as Json[])[1]!["events"] as Json[]).map((e) => [
        e["kind"],
        e["name"],
        e["exposure"],
        e["gather"],
      ]);
    const single = await alone(1);
    assert.deepStrictEqual(trace(single), [
      ["call", "hold", undefined, undefined],
      ["inject", "defer", "ineffective", undefined],
      ["inject", "delay", "applied", undefined],
      ["commit", "hold", undefined, undefined],
      ["call", "post", undefined, undefined],
      ["commit", "post", undefined, undefined],
    ]);
    assert.ok(accepted(single));
    // Negative control: while the other member of a gather of two has not
    // finished, the deferral lets the queued calls go first.
    const pair = await alone(2);
    assert.deepStrictEqual(trace(pair), [
      ["call", "hold", undefined, true],
      ["inject", "defer", "applied", undefined],
      ["inject", "delay", "applied", undefined],
      ["call", "post", undefined, undefined],
      ["commit", "post", undefined, undefined],
      ["call", "other", undefined, true],
      ["commit", "other", undefined, undefined],
      ["commit", "hold", undefined, undefined],
    ]);
    assert.ok(accepted(pair));
    // The reader refuses the same deferral at a call outside a gather.
    delete ((pair["results"] as Json[])[1]!["events"] as Json[])[0]!["gather"];
    assert.throws(() => readDocument(pair), /A defer is applied only at a call in a gather/);
  });
});

describe("every ordered fault pair (fault-pairs.json)", () => {
  const pairs = load("conformance", "fault-pairs.json");
  const faults = pairs["faults"] as { [kind: string]: Json };
  const handlers = pairs["handlers"] as { [kind: string]: "continue" | "fail" };
  const capabilities = pairs["capabilities"] as { [capability: string]: string[] };
  const cases = pairs["cases"] as Json[];

  async function pair(capability: Capability, first: string, second: string, version: string): Promise<Json> {
    const workload = async (s: Session) => {
      const act = async () => (capability === "write" ? new Receipt("fresh", true) : "fresh");
      try {
        if (capability === "write") await s.write("op", act as () => Promise<Receipt<string>>);
        else if (capability === "read") await s.read("op", act);
        else await s.call("op", act);
      } catch (error) {
        if (error instanceof Injected) return { done: 0 };
        throw error;
      }
      return { done: 1 };
    };
    const plan = Experiment.parse(
      under(version, {
        name: "pair",
        target: "pairs",
        hypothesis: "Both rules of a pair are verifiable.",
        trials: 1,
        seed: 0,
        faults: [
          { operation: "op", ...faults[first] },
          { operation: "op", ...faults[second] },
        ],
        checks: [{ kind: "max", metric: "done", limit: 1 }],
      }),
      { custom: new Set(Object.keys(handlers)) },
    );
    const interventions = new Map<string, Intervention>(
      Object.entries(handlers).map(([kind, effect]) => [kind, async () => effect]),
    );
    const result = await run(plan, workload, {
      target: "pairs",
      operations: { op: capability },
      interventions,
    });
    return plain(result.document());
  }

  test("the cases are every ordered pair of each capability's kinds", () => {
    const expected = Object.entries(capabilities).flatMap(([capability, kinds]) =>
      kinds.flatMap((first) => kinds.map((second) => [capability, first, second])),
    );
    assert.deepStrictEqual(
      cases.map((c) => [c["capability"], c["first"], c["second"]]),
      expected,
    );
    assert.equal(expected.length, 134);
  });

  for (const c of cases) {
    const capability = c["capability"] as Capability;
    const first = c["first"] as string;
    const second = c["second"] as string;
    test(`${capability} ${first} then ${second}`, async () => {
      const record = await pair(capability, first, second, V3);
      assert.deepStrictEqual(record["results"], c["results"]);
      assert.ok(accepted(record));
      // Negative control: v1 cannot tell a custom stop from a missing injection.
      assert.equal(accepted(await pair(capability, first, second, VERSION)), c["v1"]);
    });
  }
});

describe("a v1 commit binds to the attempt whose selection follows it (commit-binding.json)", () => {
  const cases = load("conformance", "commit-binding.json")["cases"] as Json[];
  test("four cases are valid", () => {
    assert.equal(cases.filter((c) => c["valid"]).length, 4);
  });
  for (const c of cases) {
    test(String(c["name"]), async () => {
      if (!c["valid"]) {
        assert.ok(!accepted(c["record"]));
        return;
      }
      readDocument(c["record"]);
      const plan = Experiment.parse({
        apiVersion: VERSION,
        name: "commit-binding",
        target: "ledger",
        hypothesis: "A commit binds to the attempt that made it.",
        trials: 1,
        seed: 0,
        faults: [
          { operation: "post", kind: "defer", agent: "worker", limit: c["defer_limit"] },
          { operation: "post", kind: "response_loss", invocation: c["loss_invocation"] },
        ],
        checks: [{ kind: "max", metric: "postings", limit: 2 }],
      });
      const result = await run(plan, ledger(new Set(c["commits"] as number[]), new Set(), false), {
        target: "ledger",
        operations: { post: "write" },
      });
      const document = plain(result.document());
      assert.deepStrictEqual(document["results"], (c["record"] as Json)["results"]);
    });
  }
});

function files(...parts: string[]): string[] {
  const directory = join(ROOT, ...parts);
  return readdirSync(directory)
    .filter((name) => name.endsWith(".json"))
    .sort()
    .map((name) => join(directory, name));
}

describe("records earlier releases wrote stay readable", () => {
  for (const path of files("conformance", "corpus", "v1alpha1", "records")) {
    test(`v1alpha1 ${path.split(/[\\/]/).pop()}`, () => {
      const record = readRecord(path);
      assert.equal(record.apiVersion, LEGACY);
      const original = JSON.parse(readFileSync(path, "utf8")) as Json;
      assert.deepStrictEqual(plain(record.document()), original);
      // The legacy contract has no verdict field.
      assert.ok(!accepted({ ...original, verdict: record.verdict }));
    });
  }
  // Each 1.0.0 record's verdict, from its file name: language-scenario-variant.
  const incomplete = new Set(["limit", "miss", "missing", "window"]);
  for (const path of files("conformance", "corpus", "v1", "records")) {
    const stem = (path.split(/[\\/]/).pop() as string).replace(/\.json$/, "");
    test(`v1 ${stem} gains only the derived verdict`, () => {
      const record = readRecord(path);
      assert.equal(record.apiVersion, VERSION);
      const original = JSON.parse(readFileSync(path, "utf8")) as Json;
      assert.ok(!("verdict" in original));
      const emitted = plain(record.document());
      const verdict = emitted["verdict"];
      delete emitted["verdict"];
      assert.deepStrictEqual(emitted, original);
      const expected = incomplete.has(stem.split("-")[1] as string)
        ? "incomplete"
        : stem.endsWith("broken")
          ? "violation"
          : "passed";
      assert.equal(verdict, expected);
      assert.equal(record.verdict, expected);
      // The re-emitted record reads back as the same run.
      assert.deepStrictEqual(plain(readDocument(plain(record.document())).document()), plain(record.document()));
    });
  }
  // The kinds that the delivery target and the distilled agent's host register.
  const custom = new Set(["lost_key", "rate_limit"]);
  // Each v3 file is named <runtime>-<definition>-<variant>.json; a record keeps
  // its design without the hypothesis.
  const frozen = (path: string, evidence: Run | Exploration) => {
    const parts = (path.split(/[\\/]/).pop() as string).replace(/\.json$/, "").split("-");
    assert.deepStrictEqual([evidence.manifest["perturb.sdk"], evidence.variant], [parts[0], parts.at(-1)]);
    const definition = Experiment.load(
      join(ROOT, "conformance", "corpus", "v3", "definitions", `${parts.slice(1, -1).join("-")}.json`),
      { custom },
    );
    assert.equal(definition.apiVersion, V3);
    assert.deepStrictEqual(evidence.design.definition(), definition.withHypothesis("redacted").definition());
  };
  for (const path of files("conformance", "corpus", "v3", "records")) {
    test(`v3 ${path.split(/[\\/]/).pop()} keeps its bytes`, () => {
      const record = readRecord(path);
      frozen(path, record);
      assert.equal(canonicalJson(record.document()), readFileSync(path, "utf8"));
    });
  }
  for (const path of files("conformance", "corpus", "v3", "searches")) {
    test(`v3 search ${path.split(/[\\/]/).pop()} keeps its bytes`, () => {
      const found = readExploration(path);
      frozen(path, found);
      assert.equal(canonicalJson(found.document()), readFileSync(path, "utf8"));
    });
  }
  test("no reader takes evidence of the preview of v3", () => {
    // What Perturb 1.20 wrote: the version under its preview name, and a design
    // that need not state its sampling (ADR 0092).
    const preview = (kind: string): Json => {
      const [path] = files("conformance", "corpus", "v3", kind);
      const document = JSON.parse(readFileSync(path as string, "utf8")) as Json;
      const { sampling: _, ...design } = document["design"] as Json;
      return { ...document, apiVersion: "perturb.dev/v3alpha1", design: { ...design, apiVersion: "perturb.dev/v3alpha1" } };
    };
    const refusal = {
      message:
        "perturb.dev/v3alpha1 evidence was a preview, and Perturb 1.20 was the last version to read it: run its " +
        "definition again after perturb migrate",
    };
    assert.throws(() => readDocument(preview("records")), refusal);
    assert.throws(() => readExplorationDocument(preview("searches")), refusal);
  });
  test("the v3 corpus is whole and its definitions keep their design", () => {
    // 15 definitions in two variants and 6 searches of them, by three runtimes.
    const counts = ["definitions", "records", "searches"].map((kind) => files("conformance", "corpus", "v3", kind).length);
    assert.deepStrictEqual(counts, [18, 90, 36]);
    for (const path of files("conformance", "corpus", "v3", "definitions")) {
      const plan = Experiment.load(path, { custom });
      assert.equal(plan.definition()["apiVersion"], V3);
      assert.deepStrictEqual(Experiment.parse(plan.definition(), { custom }).definition(), plan.definition());
    }
  });
  test("first-release definitions parse to the same design", () => {
    const paths = files("conformance", "corpus", "v1", "definitions");
    assert.equal(paths.length, 8);
    for (const path of paths) {
      const plan = Experiment.load(path, { custom: new Set(["rate_limit"]) });
      assert.equal(plan.definition()["apiVersion"], VERSION);
      const again = Experiment.parse(plan.definition(), { custom: new Set(["rate_limit"]) });
      assert.deepStrictEqual(again.definition(), plan.definition());
    }
  });
  test("previous-contract definitions migrate with an explicit deadline", () => {
    for (const path of files("conformance", "corpus", "v1alpha1", "definitions")) {
      const plan = Experiment.load(path, { custom: new Set(["rate_limit"]) });
      assert.equal(plan.definition()["apiVersion"], VERSION);
      assert.equal(plan.definition()["deadline_ms"], 300000);
      assert.ok(!("deadline_ms" in plan.definition(LEGACY)));
    }
    const legacy = load("conformance", "corpus", "v1alpha1", "definitions", "refund.json");
    assert.throws(() => Experiment.parse({ ...legacy, deadline_ms: 1000 }));
    const current = Experiment.parse({ ...legacy, apiVersion: VERSION, deadline_ms: 1000 });
    // The legacy contract cannot express a non-default deadline.
    assert.throws(() => current.definition(LEGACY));
    assert.throws(() => current.definition("perturb.dev/v2"));
  });
});
