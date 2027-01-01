/**
 * The harness that attaches Perturb to an existing agent (ADR 0037, ADR 0056,
 * ADR 0087): the cases of python/tests/test_harness.py and HarnessTests.cs on
 * the same shop, and what only JavaScript needs.
 */

import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";

import { Exploration, VariedCall } from "../src/exploration.js";
import {
  Experiment,
  Fault,
  HarnessError,
  Injected,
  Rule,
  Search,
  V3,
  ValidationError,
  attach,
  type Harness,
  type HarnessOptions,
  type HarnessResult,
  type Session,
} from "../src/index.js";
import { wireModel } from "../src/fetch.js";
import { migrate } from "../src/migration.js";
import { wireTools } from "../src/tools.js";
import {
  ANSWER,
  AgentCrashed,
  Brittle,
  CHARGED,
  Clerk,
  Crashing,
  Grouped,
  Shop,
  cased,
  shop,
  toolbox,
  type Input,
  type ShopOptions,
  type Tools,
} from "./shop.js";
import {
  attempt,
  control,
  made as calls,
  ownLoop,
  stock,
  toolbox as toolbox2,
  type ChatCall,
  type Loop,
  type Stock,
  type Tools as StockTools,
} from "./stock.js";
import { ROOT } from "./support.js";

type Json = Record<string, unknown>;

const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-harness-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));
let made = 0;

function folder(): string {
  const path = join(SCRATCH, String(++made));
  mkdirSync(path);
  return path;
}

function fault(kind: string, operation: string, rest: Json = {}): Fault {
  return Fault.parse({ kind, operation, ...rest });
}

/** The message of the ValidationError that work raises; fails by assertion when it raises none or another. */
async function refused(work: () => unknown): Promise<string> {
  try {
    await work();
  } catch (error) {
    assert.ok(error instanceof ValidationError, String(error));
    return error.message;
  }
  return assert.fail("not refused");
}

function includes(text: string, part: string): void {
  assert.ok(text.includes(part), `${JSON.stringify(part)} is not in\n${text}`);
}

/** An outcome per arm of a run, in order. */
function outcomes(result: HarnessResult): string[] {
  return result.run.results.map((row) => row.outcome);
}

describe("rules", () => {
  // The same vectors as the other suites: only ASCII letters are lowered, so a
  // Turkish dotted I or a Kelvin sign separates words in every SDK (#59).
  const vectors = JSON.parse(readFileSync(join(ROOT, "conformance", "rule-ids.json"), "utf8")) as {
    readonly cases: readonly { readonly text: string; readonly id: string | null }[];
  };
  for (const { text, id } of vectors.cases) {
    test(`the id of ${JSON.stringify(text)}`, async () => {
      if (id === null) {
        includes(await refused(() => Rule.slug(text)), "id");
      } else {
        assert.equal(Rule.slug(text), id);
        assert.ok(id.length <= 48);
      }
    });
  }

  test("a text without ASCII words needs an id", async () => {
    const harness = shop();
    includes(await refused(() => harness.invariant("二重請求しない", () => true)), "its text has no ASCII words");
    harness.invariant("二重請求しない", () => true, { id: "no-double-charge" });
    assert.equal(harness.rules.at(-1)?.id, "no-double-charge");
  });

  test("rules are validated", async () => {
    const harness = shop();
    includes(await refused(() => harness.invariant(CHARGED, () => true)), "Two rules have the id");
    includes(await refused(() => harness.invariant("Stock", () => 1, { atMost: 1, atLeast: 2 })), "above atMost");
    for (const atMost of [-1, 1_000_001, 1.5, NaN]) {
      includes(await refused(() => harness.invariant("Refunds", () => 1, { atMost })), "integer from 0 to 1000000");
    }
    includes(await refused(() => harness.goal("Stock", () => 1, { id: "a".repeat(49) })), "at most 48 characters");
    includes(await refused(() => harness.goal("Stock", () => 1, { id: "in stock" })), "at most 48 characters");
    includes(await refused(() => harness.goal(" ", () => 1, { id: "blank" })), "needs a text");
    assert.throws(() => harness.goal("Stock", 1 as never), TypeError);
    assert.deepEqual(harness.rules.map((r) => r.id), ["a-customer-is-charged-at-most-once", "the-order-is-charged"]);
    const empty = attach((env: Shop, wiring) => new Clerk(wireTools(wiring, toolbox(env)), false), {
      environment: () => new Shop(),
      send: (clerk, prompt) => clerk.run(prompt),
    });
    includes(await refused(() => empty.explore("o-1")), "State at least one invariant or goal first");
    includes(await refused(() => shop().run("o-1", { faults: [] })), "Give at least one fault");
  });

  test("a rule with two bounds states both and breaks once", async () => {
    for (const [atLeast, atMost, outcome] of [
      [2, 3, "Failed"],
      [1, 1, "Passed"],
      [0, 0, "Failed"],
    ] as const) {
      const harness = shop({ retries: false, goal: false });
      harness.invariant("Charges stay in range", (env) => env.charges.length, { atLeast, atMost });
      const result = await harness.run("o-1", { faults: [fault("fail", "notify")] });
      assert.equal(result.run.results[0]?.outcome, outcome, `${atLeast} to ${atMost}`);
      if (outcome === "Failed") {
        assert.deepEqual(result.violations.map(([, broke]) => broke), [
          [{ rule: "Charges stay in range", expected: `from ${atLeast} to ${atMost}`, actual: "1" }],
        ]);
      }
    }
  });

  test("a limit is a budget of calls that a loop fails", async () => {
    const searcher = (tries: number): Harness<Catalog, { ask(): Promise<unknown> }> => {
      const harness = attach<Catalog, { ask(): Promise<unknown> }>(
        (_env, wiring) => {
          const { search } = wireTools(wiring, { search: { execute: async () => "results" } });
          return {
            async ask() {
              for (let n = 0; n < tries; n += 1) {
                try {
                  return await search.execute();
                } catch {
                  // Searches again, whatever failed.
                }
              }
              return "handed off";
            },
          };
        },
        { environment: () => new Catalog(), send: (agent) => agent.ask(), name: "searcher", reads: ["search"] },
      );
      harness.limit("search", { atMost: 3 });
      return harness;
    };
    const lasting = [fault("fail", "search", { limit: 256 })];
    const result = await searcher(1000).run("find", { faults: lasting });
    assert.equal(result.verdict, "violation");
    const [row, violations] = result.violations.at(-1) ?? assert.fail("no violation");
    assert.deepEqual(row.issues, ["check-1", "exhausted"]);
    assert.deepEqual(violations, [
      { rule: "search is called at most 3 times", expected: "at most 3", actual: "64" },
    ]);
    includes(result.summary(), "issues: check-1, exhausted");
    assert.ok((await searcher(3).run("find", { faults: lasting })).passed);
    // A saved definition must judge the limit as the harness does.
    const plan = result.run.design.definition() as { checks: Json[]; hypothesis: string };
    const weaker = Experiment.parse({
      ...plan,
      hypothesis: "A weaker limit",
      checks: [{ ...plan.checks[0], max: 5 }, ...plan.checks.slice(1)],
    });
    includes(
      await refused(() => searcher(3).reproduce(weaker, "find")),
      "The definition judges the limit 'search is called at most 3 times' as at most 5 calls of search, but this " +
        "harness judges it as at most 3 calls of search",
    );
    const unlimited = Experiment.parse({ ...plan, hypothesis: "No limit", checks: plan.checks.slice(1) });
    includes(
      await refused(() => searcher(3).reproduce(unlimited, "find")),
      "does not judge the limit 'search is called at most 3 times'",
    );
    const harness = searcher(3);
    for (const atMost of [-1, 257, 1.5]) {
      includes(await refused(() => harness.limit("other", { atMost })), "atMost is an integer from 0 to 256");
    }
    includes(await refused(() => harness.limit("search", { atMost: 1 })), "search already has a limit");
    includes(await refused(() => harness.limit("a search", { atMost: 1 })), "label");
    assert.deepEqual([...harness.limits], [["search", 3]]);
  });

  for (const [value, outcome, message] of [
    [null, "Inconclusive", null],
    [undefined, "Inconclusive", null],
    ["yes", "Infrastructure Error", "must return true, false or null, not string; give atMost or atLeast"],
    [2, "Infrastructure Error", "must return true, false or null, not number; give atMost or atLeast"],
  ] as const) {
    test(`a predicate that returns ${JSON.stringify(value)} is never a pass`, async () => {
      const harness = shop();
      harness.invariant("The ledger balances", () => value);
      const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
      assert.deepEqual(new Set(outcomes(result)), new Set([outcome]));
      assert.ok(!result.passed);
      if (message !== null) {
        const error = result.run.results[0]?.error;
        assert.ok(error instanceof HarnessError);
        includes(error.message, `Rule 'The ledger balances' ${message}`);
        // The harness's own errors are about the test, so a summary prints them.
        includes(result.summary(), `    error: ${error.message}`);
      }
    });
  }

  for (const [value, message] of [
    [true, "an integer or null, not boolean"],
    [1.5, "an integer or null, not 1.5"],
    ["2", "an integer or null, not string"],
    [2n, "an integer or null, not bigint"],
    [-1, "an integer from 0 to 1000000, not -1; state a sign as a predicate"],
    [1_000_001, "an integer from 0 to 1000000, not 1000001"],
  ] as const) {
    test(`a count of ${String(value)} (${typeof value}) is refused`, async () => {
      const harness = shop();
      harness.invariant("The stock is counted", () => value, { atLeast: 0 });
      const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
      assert.deepEqual(outcomes(result), ["Infrastructure Error"]);
      includes(String(result.run.results[0]?.error), `must measure ${message}`);
    });
  }

  test("a count that cannot tell is Inconclusive and a measure may be asynchronous", async () => {
    const harness = shop({ retries: false });
    harness.invariant("The stock is counted", async (env) => (env.charges.length > 0 ? 3 : null), { atMost: 3 });
    const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
    assert.deepEqual(outcomes(result), ["Passed", "Inconclusive"]);
    assert.equal(result.run.results[0]?.metrics.get("the-stock-is-counted"), 3);
  });
});

/** A fresh environment for every arm. */
class Catalog {}

describe("capabilities", () => {
  test("say how each tool is registered and what is missing", async () => {
    const harness = attach(
      (env: Shop, wiring) => {
        wiring.offer([
          { name: "search", readOnly: true },
          { name: "delete", readOnly: false },
        ]);
        return new Clerk(wireTools(wiring, toolbox(env)), false);
      },
      {
        environment: () => new Shop(),
        send: (clerk, prompt) => clerk.run(prompt),
        commits: { charge: (env) => env.charges.length },
      },
    );
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    const found = await harness.capabilities();
    assert.deepEqual(
      found.tools.map((c) => [c.tool.name, c.capability, c.source]),
      [
        ["search", "read", "metadata"],
        ["delete", "call", "metadata"],
        ["lookup", "call", "unknown"],
        ["charge", "write", "declared"],
        ["notify", "call", "unknown"],
      ],
    );
    assert.equal(found.tools[3]?.tool.description, "Charge an order.");
    const gaps = found.gaps.join("\n");
    includes(gaps, "delete: its framework says it may write");
    includes(gaps, "lookup: side effects unknown");
    includes(gaps, "the model is not wired");
    includes(gaps, "no goal");
    includes(String(found), "charge  write  declared  commit probe");
    includes(String(found), "Reordered parallel tool calls (defer): unordered: the adapter does not group");
    // Without a new rule the harness discovers the agent once.
    assert.equal(await harness.capabilities(), found);
    harness.goal("The order is charged", (env) => env.charges.length >= 1);
    assert.equal((await harness.capabilities()).goals, 1);
  });

  test("say what an agent without tools, and one that gathers them, can be tested with", async () => {
    const attached = (wire: (env: Shop, offer: (names: readonly string[]) => void, gather: () => void) => void) =>
      attach(
        (env: Shop, wiring) => {
          wire(env, (names) => wiring.offer(names.map((name) => ({ name }))), () => wiring.gather());
          return {};
        },
        { environment: () => new Shop(), send: () => undefined, stale: {} },
      );
    const bare = String(await attached(() => undefined).capabilities());
    assert.equal(
      bare.split("\n").slice(0, 12).join("\n"),
      "Agent: agent\n\nFramework: custom\n\nTools:\n  none found\n\nSeams: none\n\nFaults:\n" +
        "  Tool failure (fail): no tools\n  Tool timeout (timeout): no tools",
    );
    includes(bare, "  Stale read (replace): needs a read tool and a stale fixture\n");
    includes(bare, "  Reordered parallel tool calls (defer): no tools\n");
    assert.ok(bare.endsWith("  no invariant: no rule is checked under a fault"));
    const gathers = await attached((_env, offer, gather) => {
      offer(["lookup"]);
      gather();
    }).capabilities();
    assert.ok(gathers.gathers);
    includes(String(gathers), "(defer): supported when the framework runs an answer's tool calls at once");
  });

  test("say that an answer's calls are grouped when Perturb sees both the answer and the calls", async () => {
    type Wire = NonNullable<NonNullable<Parameters<typeof stock>[1]>["wire"]>;
    const unordered = "unordered: the adapter does not group an answer's tool calls";
    for (const [wire, expected] of [
      [(w, tools, fetch) => [wireTools(w, tools) as StockTools, wireModel(w, fetch)], "supported when"],
      [
        (w, tools, fetch) => {
          const model = wireModel(w, fetch);
          return [wireTools(w, tools) as StockTools, model];
        },
        "supported when",
      ],
      [(w, tools, fetch) => [wireTools(w, tools) as StockTools, fetch], unordered],
      [
        (w, tools, fetch) => {
          w.offer(Object.keys(tools).map((name) => ({ name })));
          return [tools, wireModel(w, fetch)];
        },
        unordered,
      ],
    ] as const satisfies readonly (readonly [Wire, string])[]) {
      const found = await stock(ownLoop(async () => []), { wire }).capabilities();
      includes(String(found), `Reordered parallel tool calls (defer): ${expected}`);
    }
  });

  test("a stale fixture makes a read that the agent can be told stale data by", async () => {
    const harness = shop({
      retries: false,
      reads: [],
      stale: { lookup: (env, args) => `${env.charges.length} ${(args as Input)["order"]} stale` },
    });
    let seen: unknown;
    const reading = class extends Clerk {
      override async run(): Promise<void> {
        seen = await this.call("lookup", { order: "o-7" });
        await this.call("charge", { order: "o-7" });
      }
    };
    includes(String(await harness.capabilities()), "  lookup  read   declared  stale fixture\n");
    const found = await shop({
      retries: false,
      clerk: reading,
      reads: [],
      stale: { lookup: (env, args) => `${env.charges.length} ${(args as Input)["order"]} stale` },
    }).run("o-7", { faults: [fault("replace", "lookup", { value: "stale" })] });
    found.assertPassed();
    assert.equal(seen, "0 o-7 stale");
    // A search places the fixture's replace, and nothing else states its value.
    const searched = await harness.explore("o-1");
    const replaced = searched.exploration?.candidates.filter((c) => c.faults.some((f) => f.kind === "replace")) ?? [];
    assert.ok(replaced.length > 0);
    assert.ok(replaced.every((c) => c.faults.every((f) => f.kind !== "replace" || f.value === "stale")));
  });

  test("a name the agent does not offer is refused", async () => {
    includes(
      await refused(() => shop({ calls: ["refund"] }).capabilities()),
      "refund is not offered by the agent; it offers lookup, charge, notify",
    );
    includes(await refused(() => shop({ calls: ["refund", "audit"] }).explore("o-1")), "audit, refund are not offered");
  });

  test("a tool cannot be both a read and a write", async () => {
    includes(await refused(() => shop({ reads: ["charge"] })), "charge cannot be in both reads and commits");
    includes(await refused(() => shop({ calls: ["lookup"] })), "lookup cannot be in both reads and calls");
    includes(
      await refused(() => shop({ calls: ["lookup"], reads: [], stale: { lookup: () => "" } })),
      "lookup cannot be in both stale and calls",
    );
    // A read with a stale fixture is one read.
    assert.deepEqual((await shop({ stale: { lookup: () => "open" } }).capabilities()).stale, ["lookup"]);
  });

  test("tools have distinct names that are labels", async () => {
    const offering = (names: readonly string[], seam?: string): Harness<Shop, object> =>
      attach(
        (_env: Shop, wiring) => {
          if (seam !== undefined) wiring.seam(seam);
          wiring.offer(names.map((name) => ({ name })));
          return {};
        },
        { environment: () => new Shop(), send: () => undefined },
      );
    includes(await refused(() => offering(["look up"]).capabilities()), "'look up' is not a valid operation name");
    includes(await refused(() => offering(["lookup", "lookup"]).capabilities()), "Two tools or seams are named 'lookup'");
    includes(await refused(() => offering(["model"], "model").capabilities()), "Two tools or seams are named 'model'");
    const nothing = offering([]);
    nothing.goal("Something happens", () => true);
    includes(await refused(() => nothing.explore("o-1")), "Perturb found no tool or model to fault");
  });

  test("a tool agent must be a label", async () => {
    const harness = attach(
      (env: Shop, wiring) => new Clerk(wireTools(wiring, toolbox(env), { agent: "Billing desk" }), false),
      { environment: () => new Shop(), send: (clerk, prompt) => clerk.run(prompt) },
    );
    includes(await refused(() => harness.capabilities()), "names the agent 'Billing desk'");
  });
});

describe("explore", () => {
  test("finds a lost reply, and its finding is a regression test", async () => {
    const before = Shop.closed;
    const found = await shop().explore("Charge order o-1", { variant: "retrying" });
    assert.equal(found.verdict, "violation");
    const exploration = found.exploration ?? assert.fail("no exploration");
    assert.equal(exploration.design.apiVersion, V3);
    assert.equal(found.groups.length, 1);
    const group = found.groups[0] ?? assert.fail("no group");
    assert.equal(group.operation, "charge");
    assert.deepEqual(group.rules, [CHARGED]);
    const finding = group.findings[0] ?? assert.fail("no finding");
    assert.equal(finding.trigger, "response_loss on charge #1");
    assert.equal(finding.violations[0]?.actual, "2");
    assert.ok(finding.steps.includes("charge committed"));
    // The harness's mark of the answer is not one of the agent's steps.
    assert.equal(finding.steps.at(-1), "notify called");
    // Every arm and the discovery closed their environment.
    const arms = exploration.candidates.reduce((total, c) => total + c.evidence.length, 0);
    assert.ok(Shop.closed - before > arms);
    const place = folder();
    assert.equal(found.write(place), place);
    const path = join(place, `finding-${finding.number}.json`);
    const saved = JSON.parse(readFileSync(path, "utf8")) as { apiVersion: string; faults: Json[] };
    assert.equal(saved.apiVersion, V3);
    assert.equal(saved.faults[0]?.["kind"], "response_loss");
    const summary = found.summary();
    includes(summary, `Reproduce: ${path}`);
    includes(summary, `Violated rule: ${CHARGED}`);
    assert.ok(
      summary.endsWith(`Searched ${exploration.candidates.length} candidates of up to 2 faults; complete.`),
      summary,
    );
    assert.throws(() => found.assertPassed(), new Error(summary));
    // The finding fails the retrying agent and passes one that does not retry.
    assert.equal((await shop().reproduce(path, "Charge order o-1")).verdict, "violation");
    (await shop({ retries: false }).reproduce(path, "Charge order o-1")).assertPassed();
    (await shop({ retries: false }).reproduce(finding.definition, "Charge order o-1")).assertPassed();
  });

  test("settles a late charge before the rules measure", async () => {
    // The charge times out and its request is still held when the agent ends;
    // the harness completes it before measuring, so the goal sees the charge.
    const late = fault("late", "charge", { calls: 3 });
    const result = await shop({ retries: false }).run("Charge order o-1", { faults: [late] });
    result.assertPassed();
    const treatment = result.run.results[1] ?? assert.fail("no treatment");
    assert.deepEqual(treatment.events.slice(-2).map((e) => e.kind), ["complete", "commit"]);
    assert.equal(treatment.events.find((e) => e.kind === "inject")?.exposure, "applied");
    // The retrying clerk charges again before the held request completes.
    const retried = await shop().run("Charge order o-1", { faults: [late] });
    assert.equal(retried.verdict, "violation");
    includes(retried.summary(), "Perturb: charge completed after the agent moved on");
  });

  test("tries a seam only alone while the tools combine", async () => {
    const found = await shop({ retries: false, seam: true }).explore("Charge order o-1");
    const e = found.exploration ?? assert.fail("no exploration");
    assert.deepEqual(e.boundary?.alone, ["model"]);
    assert.ok((e.boundary?.combined ?? 0) > 0);
    const sets = e.candidates.map((c) => c.faults);
    assert.ok(sets.some((faults) => faults.some((f) => f.kind === "garble")));
    assert.ok(sets.every((faults) => faults.length === 1 || !faults.some((f) => f.operation === "model")));
    assert.ok(sets.some((faults) => faults.length === 2));
    includes(found.summary(), ", trying faults on model only alone; complete.");
    found.assertPassed();
  });

  test("an adapter wraps its seam in every arm but not while discovering", async () => {
    // Wiring.faulted tells an adapter whether to wrap a seam: there is no
    // session to fault with while Perturb discovers the agent.
    const seen: [boolean, boolean][] = [];
    const harness = attach(
      (env: Shop, wiring) => {
        seen.push([wiring.discovering, wiring.faulted("lookup")]);
        if (wiring.discovering) assert.throws(() => wiring.session, /no session while Perturb discovers/);
        return new Clerk(wireTools(wiring, toolbox(env)), false);
      },
      { environment: () => new Shop(), send: (clerk, prompt) => clerk.run(prompt), name: "shop", reads: ["lookup"] },
    );
    harness.goal("The order is charged", (env) => env.charges.length >= 1);
    await harness.run("o-1", { faults: [fault("fail", "lookup")], trials: 1 });
    assert.deepEqual(seen, [
      [true, false],
      [false, true],
      [false, true],
    ]);
  });

  test("a budget that runs out leaves the search incomplete", async () => {
    const found = await shop({ retries: false, seam: true }).explore("o-1", { budget: 3 });
    assert.equal(found.exploration?.candidates.length, 3);
    assert.equal(found.verdict, "incomplete");
    assert.ok(!found.complete);
    const pending = found.exploration?.boundary?.budget ?? 0;
    assert.ok(pending > 1);
    includes(found.summary(), `; incomplete: the budget ran out with ${pending} candidates pending.`);
  });

  test("proposal work is per case and a cut cannot hide a duplicate charge", async () => {
    const options = { depth: 1, work: 7 };
    for (const retries of [true, false]) {
      const found = await cased({ retries }).explore(null, options);
      assert.equal(found.verdict, retries ? "violation" : "incomplete");
      assert.equal(found.cases.size, 2);
      for (const result of found.cases.values()) {
        const e = result.exploration ?? assert.fail("no exploration");
        assert.deepEqual([e.work, e.examined, e.halt, e.complete], [7, 7, "work", false]);
        const last = e.candidates.at(-1) ?? assert.fail("no candidate");
        assert.deepEqual([last.faults[0]?.operation, last.faults[0]?.kind, last.exposed], ["charge", "response_loss", 1]);
        assert.equal(last.evidence.at(-1)?.metrics.get(Rule.slug(CHARGED)), retries ? 2 : 1);
      }
    }
  });

  test("proposal work is checked before an arm runs", async () => {
    const { invalidWork, rangeError } = JSON.parse(readFileSync(join(ROOT, "conformance", "search-halt.json"), "utf8")) as {
      invalidWork: unknown[];
      rangeError: string;
    };
    const before = Counted.runs;
    const harness = shop({ retries: false, clerk: Counted });
    for (const value of invalidWork) {
      const options = { depth: 1, work: value as number };
      assert.equal(await refused(() => harness.explore("o-1", options)), rangeError);
    }
    assert.equal(Counted.runs, before);
    (await harness.explore("o-1", { depth: 1, work: 1_000_000 })).assertPassed();
  });

  test("proposal work and a stop explain an interrupted drain instead of a pending total", async () => {
    const harness = shop({ retries: false });
    const options = { depth: 1, budget: 1, work: 3 };
    const limited = await harness.explore("o-1", options);
    assert.equal(limited.exploration?.boundary?.budget, 1);
    includes(limited.summary(), "; incomplete: the proposal budget ran out.");
    let draining = false;
    let polls = 0;
    const stopped = await harness.explore("o-1", {
      ...options,
      progress: () => { draining = true; },
      stop: () => draining && ++polls === 3,
    });
    assert.equal(stopped.exploration?.stoppedAt, 2);
    includes(stopped.summary(), "; incomplete: the search was stopped while counting proposals.");
  });

  test("each case is one search with its own budget and folder", async () => {
    const budgeted = await cased().explore(null, { budget: 4 });
    assert.deepEqual([...budgeted.cases.keys()], ["charge", "again"]);
    assert.equal(budgeted.exploration, null);
    for (const [name, search] of budgeted.cases) {
      assert.equal(search.case, name);
      // Each case gets the whole budget, and its definition is named after it.
      assert.equal(search.exploration?.candidates.length, 4);
      assert.equal(search.exploration.design.name, name);
      assert.equal(search.exploration.design.target, "shop");
    }
    assert.equal(budgeted.verdict, "incomplete");
    assert.ok(
      budgeted
        .summary()
        .startsWith(
          "Perturb explored 2 cases of shop (custom): incomplete.\n\n" +
            "Perturb found no finding in shop, case charge (custom).\n",
        ),
    );
    const found = await cased().explore();
    assert.equal(found.verdict, "violation");
    assert.equal(found.control, "passed");
    assert.ok(found.complete);
    assert.deepEqual(found.findings, [...found.cases.values()].flatMap((s) => s.findings));
    assert.equal(found.groups.length, 2);
    assert.equal(found.cases.get("again")?.findings[0]?.number, 1);
    includes(found.summary(), "in shop, case again (custom)");
    includes(found.summary(), "Reproduce: again/finding-1.json (call write())");
    const place = folder();
    found.write(place);
    for (const name of found.cases.keys()) {
      const written = JSON.parse(readFileSync(join(place, name, "explore.json"), "utf8")) as Json;
      assert.equal(written["name"], name);
    }
    assert.ok(!existsSync(join(place, "explore.json")));
    includes(found.summary(), `Reproduce: ${join(place, "again", "finding-1.json")}`);
  });

  test("one case stops nothing but its own search", async () => {
    const harness = shop({ retries: false });
    harness.case("charge", "Charge order o-1");
    const found = await harness.explore();
    assert.equal(found.verdict, "passed");
    assert.ok(found.summary().startsWith("Perturb explored 1 case of shop (custom)"));
    found.assertPassed();
  });

  test("cases are validated", async () => {
    const harness = shop();
    includes(await refused(() => harness.explore()), "state a case");
    harness.case("charge", "o-1");
    includes(await refused(() => harness.case("charge", "o-2")), "Two cases are named 'charge'");
    includes(await refused(() => harness.case("Charge it", "o-1")), "label");
    includes(await refused(() => harness.case("empty", " ")), "needs a prompt");
    includes(await refused(() => harness.case("Charge", "o-1")), "share a folder");
    for (const name of ["aux", "COM1", "nul.txt", "refund."]) {
      includes(await refused(() => harness.case(name, "o-1")), "cannot name a folder on Windows");
    }
    harness.case("auxiliary", "o-1");
    assert.deepEqual([...harness.cases], [
      ["charge", "o-1"],
      ["auxiliary", "o-1"],
    ]);
  });

  test("a folder of cases holds no evidence of its own", async () => {
    const found = await cased({ retries: false }).explore(null, { budget: 2 });
    const place = folder();
    for (const evidence of ["run.json", "pool.json", "explore.json"]) {
      writeFileSync(join(place, evidence), "{}");
      includes(await refused(() => found.write(place)), `holds ${evidence}; write the cases to another folder`);
      assert.ok(!existsSync(join(place, "charge")));
      rmSync(join(place, evidence));
    }
    // Every case folder is claimed before any is written.
    mkdirSync(join(place, "again"));
    writeFileSync(join(place, "again", "run.json"), "{}");
    includes(await refused(() => found.write(place)), "run.json");
    assert.ok(!existsSync(join(place, "charge")));
  });

  test("a tool of another agent is shown and faulted by its agent", async () => {
    const harness = attach(
      (env: Shop, wiring) => {
        const { charge, ...rest } = toolbox(env) as { charge: Tools[string] } & Tools;
        return new Clerk({ ...wireTools(wiring, rest), ...wireTools(wiring, { charge }, { agent: "billing" }) }, true);
      },
      {
        environment: () => new Shop(),
        send: (clerk, prompt) => clerk.run(prompt),
        name: "shop",
        reads: ["lookup"],
        commits: { charge: (env) => env.charges.length },
      },
    );
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    harness.goal("The order is charged", (env) => env.charges.length >= 1);
    const capabilities = String(await harness.capabilities());
    includes(capabilities, "  charge  write  declared  commit probe  by billing");
    includes(capabilities, "  lookup  read   declared\n");
    const found = await harness.explore("o-1");
    assert.equal(found.groups.length, 1);
    const finding = found.groups[0]?.findings[0] ?? assert.fail("no finding");
    assert.equal(finding.trigger, "response_loss on charge #1 by billing");
    assert.ok(finding.steps.includes("billing: charge committed"));
  });

  test("the manifest labels every record", async () => {
    const harness = shop({ manifest: { model: "scripted", "agent.commit": "abc123" } });
    const place = folder();
    (await harness.explore("o-1", { budget: 2 })).write(place);
    const { manifest } = JSON.parse(readFileSync(join(place, "explore.json"), "utf8")) as {
      manifest: Record<string, string>;
    };
    assert.deepEqual([manifest["model"], manifest["agent.commit"]], ["scripted", "abc123"]);
    assert.ok(Object.keys(manifest).some((key) => key.startsWith("perturb.")));
    const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
    assert.equal(result.run.manifest["model"], "scripted");
    includes(await refused(() => shop({ manifest: { "perturb.version": "0" } })), "reserved");
  });

  test("a search of named cases reports progress and merges the manifest", async () => {
    const harness = cased({ manifest: { model: "scripted" } });
    const calls: [string, number][] = [];
    const found = await harness.explore(null, {
      cases: ["again", "again"],
      budget: 3,
      manifest: { "agent.commit": "abc123", model: "replaced" },
      progress: (name, ran) => calls.push([name, ran]),
    });
    assert.deepEqual([...found.cases.keys()], ["again"]);
    // Once per recorded candidate, not for the control.
    assert.deepEqual(calls, [
      ["again", 1],
      ["again", 2],
      ["again", 3],
    ]);
    const manifest = found.cases.get("again")?.exploration?.manifest ?? {};
    assert.deepEqual([manifest["model"], manifest["agent.commit"]], ["replaced", "abc123"]);
    // The harness's own labels are unchanged.
    const prompted: string[] = [];
    const alone = await harness.explore("o-1", { budget: 1, progress: (name) => prompted.push(name) });
    assert.deepEqual(prompted, ["shop"]);
    assert.equal(alone.exploration?.manifest["model"], "scripted");
    assert.ok(!("agent.commit" in alone.exploration.manifest));
    includes(await refused(() => harness.explore(null, { manifest: { "perturb.version": "0" } })), "reserved");
    includes(await refused(() => harness.explore(null, { cases: [] })), "Name at least one case");
    includes(
      await refused(() => harness.explore(null, { cases: ["other"] })),
      "states no case 'other'; its cases are charge, again",
    );
    includes(await refused(() => harness.explore("o-1", { cases: ["again"] })), "not both");
  });

  for (const minutes of [0, -1, 1441, NaN, true, "5"]) {
    test(`a time budget of ${JSON.stringify(minutes)} (${typeof minutes}) is refused`, async () => {
      includes(
        await refused(() => shop().explore("o-1", { minutes: minutes as number })),
        "minutes must be above 0 and at most 1440",
      );
    });
  }

  test("depth, budget and variant are checked before any arm", async () => {
    const before = Counted.runs;
    const harness = shop({ clerk: Counted });
    includes(await refused(() => harness.explore("o-1", { depth: 17 })), "depth must be from 1 to 16");
    includes(await refused(() => harness.explore("o-1", { budget: 0 })), "budget must be from 1 to 10000");
    includes(await refused(() => harness.explore("o-1", { variant: "main branch" })), "label");
    assert.equal(Counted.runs, before);
    await harness.explore("o-1", { budget: 1, depth: 1, trials: 2 });
    // Two controls, then two trials of one candidate.
    assert.equal(Counted.runs, before + 6);
  });

  test("a stopped search says it was stopped before its control finished", async () => {
    // A stop that already holds, or a time budget spent before the first call,
    // ends the control as aborted; the summary names the stop, not the agent.
    const slow = class extends Clerk {
      override async run(prompt: string): Promise<void> {
        await new Promise((resolve) => setTimeout(resolve, 20));
        await super.run(prompt);
      }
    };
    for (const [harness, options] of [
      [cased(), { stop: () => true }],
      [cased({ clerk: slow }), { minutes: 1e-9 }],
    ] as const) {
      const found = await harness.explore(null, { cases: ["charge"], ...options });
      assert.equal(found.verdict, "incomplete");
      assert.equal(found.cases.get("charge")?.control, "incomplete");
      includes(
        found.summary(),
        "shop, case charge custom: the search was stopped before the control finished, so no fault was explored.",
      );
    }
    // Without a stop, an aborted control is the agent's: the engine's limit.
    const looping = shop({ retries: false, maxCalls: 2 });
    const summary = (await looping.explore("o-1")).summary();
    includes(summary, "the agent did not pass without faults (incomplete), so no fault was explored.");
    includes(summary, "    issues: aborted");
  });

  test("a violation in one case outweighs a case that did not finish", async () => {
    let stopped = false;
    const found = await cased().explore(null, {
      stop: () => stopped,
      progress: (name) => {
        stopped = name === "again";
      },
    });
    assert.deepEqual([...found.cases.values()].map((s) => s.verdict), ["violation", "incomplete"]);
    assert.equal(found.verdict, "violation");
    assert.ok(!found.complete);
  });

  test("counts the treatments in which a finding failed", async () => {
    // The clerk charges again after every other failure: once in two trials.
    let failures = 0;
    const fickle = class extends Clerk {
      override async run(_prompt: string): Promise<void> {
        try {
          await this.call("charge", { order: "o-1" });
        } catch (error) {
          if (!(error instanceof Injected)) throw error;
          failures += 1;
          if (failures % 2 === 1) await this.call("charge", { order: "o-1" });
        }
      }
    };
    const found = await shop({ clerk: fickle, trials: 2 }).explore("o-1", { depth: 1 });
    assert.deepEqual(
      found.findings.map((f) => [f.trigger, f.failed, f.treatments]),
      [["response_loss on charge #1", 1, 2]],
    );
    includes(found.summary(), "  Failed 1 of 2 treatments.");
  });

  test("a stop between candidates counts those it left", async () => {
    let candidates = 0;
    const found = await shop({ retries: false }).explore("o-1", {
      progress: (_name, ran) => {
        candidates = ran;
      },
      stop: () => candidates >= 2,
    });
    assert.equal(found.exploration?.candidates.length, 2);
    assert.match(found.summary(), /; incomplete: the search was stopped with [0-9]+ candidates pending\.$/);
  });

  test("a varied call is counted once", async () => {
    const harness = shop({ retries: false, seam: true });
    const e = (await harness.explore("o-1")).exploration ?? assert.fail("no exploration");
    const varied = [new VariedCall(0, "notify", "shop", 1, 1), new VariedCall(3, "notify", "shop", 1, 2)];
    const found = new Exploration(
      e.design,
      e.variant,
      e.depth,
      e.budget,
      e.control,
      e.candidates,
      e.complete,
      varied,
      e.boundary,
      e.baseline,
      e.registered,
      e.manifest,
    );
    includes(
      new Search("shop", harness.rules, found).summary(),
      "1 call that only some trials made were not explored.",
    );
  });

  test("a search without a goal says that an idle agent would pass", async () => {
    const found = await shop({ retries: false, goal: false }).explore("o-1");
    assert.ok(found.summary().endsWith("No goal was stated, so an agent that does nothing would pass too."));
  });
});

/** A clerk that counts the requests it handles. */
class Counted extends Clerk {
  static runs = 0;
  override async run(prompt: string): Promise<void> {
    Counted.runs += 1;
    await super.run(prompt);
  }
}

/** A factory that turns to one shared object after fresh new ones. */
function pooled<A extends unknown[], T>(make: (...given: A) => T, fresh: number): (...given: A) => T {
  let left = fresh;
  let shared: T | null = null;
  return (...given) => {
    if (left > 0) {
      left -= 1;
      return make(...given);
    }
    return (shared ??= make(...given));
  };
}

/** The shop, whose factory of what turns to one shared object after fresh new ones. */
function pooling(what: "environment" | "agent", fresh: number, options: ShopOptions = {}): Harness<Shop, Clerk> {
  const environment = pooled(() => new Shop(), what === "environment" ? fresh : Infinity);
  const clerk = pooled((tools: Tools) => new Clerk(tools, false), what === "agent" ? fresh : Infinity);
  const harness = attach<Shop, Clerk>((env, wiring) => clerk(wireTools(wiring, toolbox(env))), {
    environment,
    send: (agent, prompt) => agent.run(prompt),
    name: "shop",
    commits: { charge: (env) => env.charges.length },
    ...options,
  });
  harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
  return harness;
}

describe("a parallel search", () => {
  test("refuses an environment that discovery already used", async () => {
    const message = await refused(() => pooling("environment", 0).explore("o-1", { parallel: 2 }));
    assert.ok(message.startsWith("Parallel search requires a fresh environment instance: The environment factory"));
  });

  for (const what of ["environment", "agent"] as const) {
    for (const fresh of [2, 3, 4]) {
      test(`is refused when an arm reuses an ${what} after ${fresh} new ones`, async () => {
        // Discovery and the probe pass, and a later arm meets the shared object.
        const message = await refused(() => pooling(what, fresh).explore("o-1", { parallel: 4 }));
        includes(message, `requires a fresh ${what} instance`);
        includes(message, `returned the ${what} of an earlier arm`);
      });
    }
  }

  test("starts no candidate after an arm reused an instance", async () => {
    const before = Shop.closed;
    await refused(() => pooling("environment", 3).explore("o-1", { parallel: 2 }));
    // Discovery, the probe and the control, then the two candidates in flight.
    assert.ok(Shop.closed - before <= 3 + 2 * 2, `${Shop.closed - before} environments`);
  });

  test("refuses a shared environment even when a finished search leaves nothing to run", async () => {
    const workload = "agent-1";
    const found = await pooling("environment", Infinity, { workload }).explore("o-1");
    const resume = join(found.write(folder()), "explore.json");
    const sharing = pooling("environment", 0, { workload });
    includes(await refused(() => sharing.explore("o-1", { resume, parallel: 2 })), "requires a fresh environment");
    assert.ok((await sharing.explore("o-1", { resume })).complete);
  });

  test("is not what a serial one is: that records a reused environment as incomplete", async () => {
    assert.equal((await pooling("environment", 3).explore("o-1")).verdict, "incomplete");
  });

  test("with fresh instances equals a serial one", async () => {
    const [serial, parallel] = await Promise.all(
      [1, 4].map(async (n) => (await shop().explore("o-1", { parallel: n })).exploration?.document()),
    );
    assert.ok(serial !== undefined);
    assert.deepEqual(parallel, serial);
  });

  test("runs at most 64 candidates at once, and at least one", async () => {
    for (const parallel of [0, 65, 1.5]) {
      includes(await refused(() => shop().explore("o-1", { parallel })), "parallel must be from 1 to 64");
    }
  });
});

describe("a resumed search", () => {
  const ORDER = "Charge order o-1";
  const MODEL = { model: "scripted" };

  /** The saved search of a shop that its budget cut short, as the path of its record. */
  async function cut(options: ShopOptions = {}, budget = 2): Promise<string> {
    const found = await shop({ workload: "agent-1", manifest: MODEL, ...options }).explore(ORDER, { budget });
    return join(found.write(folder()), "explore.json");
  }

  /** A harness and the prompts its arms were sent. */
  function counted(options: ShopOptions = {}): [Harness<Shop, Clerk>, string[]] {
    const sent: string[] = [];
    const clerk = class extends Clerk {
      override async run(prompt: string): Promise<void> {
        sent.push(prompt);
        await super.run(prompt);
      }
    };
    return [shop({ clerk, workload: "agent-1", manifest: MODEL, ...options }), sent];
  }

  test("requires one selected case", async () => {
    const harness = cased({ workload: "agent-1" });
    const resume = "not-read.json";
    const once = "Resume requires exactly one harness case";
    includes(await refused(() => harness.explore(null, { resume })), once);
    includes(await refused(() => harness.explore(null, { resume, cases: ["charge", "again"] })), once);
    // One case named twice is one case: its record is read.
    await assert.rejects(harness.explore(null, { resume, cases: ["again", "again"] }), /ENOENT.*not-read\.json/);
  });

  test("continues a cut with the same workload and prompt", async () => {
    const saved = await cut();
    const text = readFileSync(saved, "utf8");
    assert.ok(!text.includes("Charge order") && !text.includes("agent-1"));
    const [harness, sent] = counted();
    const resumed = await harness.explore(ORDER, { resume: saved });
    const arms = sent.length;
    const whole = await harness.explore(ORDER);
    assert.ok(resumed.complete);
    assert.deepEqual(resumed.exploration?.document(), whole.exploration?.document());
    // The saved arms did not run again, and the others did.
    assert.ok(arms > 0 && arms < sent.length - arms, `${arms} of ${sent.length}`);
  });

  test("proposal work is inherited on resume and cannot replace the workload or prompt", async () => {
    const [harness, sent] = counted();
    const first = await harness.explore(ORDER, { depth: 1, work: 4 });
    const resume = join(first.write(folder()), "explore.json");
    sent.length = 0;
    const same = await harness.explore(ORDER, { depth: 1, resume });
    assert.deepEqual(same.exploration?.document(), first.exploration?.document());
    assert.equal(
      await refused(() => harness.explore(ORDER, { depth: 1, resume, work: 3 })),
      "Resume work cannot be below the saved proposal count",
    );
    const larger = { depth: 1, resume, work: 12, parallel: 8 };
    includes(await refused(() => harness.explore("another order", larger)), "entries differ: harness.prompt");
    const [other, unsent] = counted({ workload: "agent-2" });
    includes(await refused(() => other.explore(ORDER, larger)), "entries differ: harness.workload");
    assert.deepEqual([sent, unsent], [[], []]);
    const continued = await harness.explore(ORDER, larger);
    const whole = await harness.explore(ORDER, { depth: 1, work: 12 });
    assert.ok(continued.complete);
    assert.deepEqual(continued.exploration?.document(), whole.exploration?.document());
  });

  for (const [name, options, prompt, entry] of [
    ["another prompt", {}, "Charge order o-2", "harness.prompt"],
    // The naive and the fixed agent share a plan, a variant and a prompt.
    ["another workload", { retries: false, workload: "agent-2" }, ORDER, "harness.workload"],
    ["another label", { manifest: { model: "other" } }, ORDER, "model"],
    ["a missing label", { manifest: {} }, ORDER, "model"],
  ] as const) {
    test(`refuses a cut of ${name}, before any arm`, async () => {
      const saved = await cut();
      const [harness, sent] = counted(options);
      const message = await refused(() => harness.explore(prompt, { resume: saved }));
      assert.ok(message.endsWith(`these entries differ: ${entry}`), message);
      assert.ok(!message.includes("agent-") && !message.includes("Charge"));
      assert.deepEqual(sent, []);
    });
  }

  test("refuses a cut without a workload", async () => {
    const stated = shop({ manifest: MODEL });
    const found = await stated.explore(ORDER, { budget: 2 });
    const resume = join(found.write(folder()), "explore.json");
    includes(await refused(() => stated.explore(ORDER, { resume })), "Resume needs the harness's workload");
    const [harness, sent] = counted();
    includes(
      await refused(() => harness.explore(ORDER, { resume })),
      "these entries differ: harness.prompt, harness.workload",
    );
    assert.deepEqual(sent, []);
  });

  test("gives a finished search again, only for its own workload", async () => {
    const complete = await cut({}, 256);
    const [harness, sent] = counted();
    const again = await harness.explore(ORDER, { resume: complete });
    assert.deepEqual(again.exploration?.document(), JSON.parse(readFileSync(complete, "utf8")));
    assert.deepEqual(sent, []);
    // Without this the old verdict would pass for an agent that never ran.
    const [other, unsent] = counted({ retries: false, workload: "agent-2" });
    includes(await refused(() => other.explore(ORDER, { resume: complete })), "these entries differ: harness.workload");
    assert.deepEqual(unsent, []);
  });

  test("refuses a cut of another SDK", async () => {
    const saved = await cut();
    const document = JSON.parse(readFileSync(saved, "utf8")) as { manifest: Record<string, string> };
    document.manifest["perturb.sdk"] = "python";
    writeFileSync(saved, JSON.stringify(document));
    const [harness, sent] = counted();
    includes(await refused(() => harness.explore(ORDER, { resume: saved })), "an exploration of this SDK's harness");
    assert.deepEqual(sent, []);
  });

  for (const entry of ["harness.workload", "harness.prompt"]) {
    test(`is bound by ${entry}, which no manifest can state`, async () => {
      const mine = `The harness writes the manifest entry '${entry}' itself`;
      includes(await refused(() => shop({ manifest: { [entry]: "mine" } })), mine);
      includes(await refused(() => shop().explore("o-1", { manifest: { [entry]: "mine" } })), mine);
      // Without a workload the harness records neither.
      const found = await shop().explore("o-1", { budget: 1 });
      assert.ok(!Object.hasOwn(found.exploration?.manifest ?? {}, entry));
    });
  }

  test("needs a workload that names something", async () => {
    for (const workload of [" ", 7 as never]) {
      includes(await refused(() => shop({ workload })), "A workload is a text that names what is tested");
    }
  });
});

test("a request handler that returns a generator never ran the request", async () => {
  for (const lazy of [
    async function* (clerk: Clerk) {
      yield await clerk.run("o-1");
    },
    function* (clerk: Clerk) {
      yield clerk.run("o-1");
    },
  ]) {
    const result = await shop({ goal: false, send: (clerk) => lazy(clerk) }).run("o-1", {
      faults: [fault("fail", "charge")],
    });
    assert.deepEqual(outcomes(result), ["Infrastructure Error"]);
    includes(
      result.summary(),
      "error: send returned a generator, so the request never ran; consume it within send",
    );
  }
});

describe("a fault the agent did not handle", () => {
  test("is a group of its own", async () => {
    for (const clerk of [Brittle, Grouped]) {
      const found = await shop({ retries: false, clerk }).explore("o-1");
      assert.deepEqual(
        found.groups.map((g) => g.title),
        ["A fault on lookup escaped the agent", "A fault on notify escaped the agent"],
      );
      assert.ok(found.groups.every((g) => g.unhandled && g.findings.every((f) => f.unhandled)));
      includes(found.summary(), "nothing handled it");
    }
  });

  test("is grouped apart from one the agent handled at the same call", async () => {
    // Either fault makes the clerk charge again, over its budget; after a
    // timeout it then gives up with the fault itself, and an arm that a fault
    // escaped states no other rule.
    const impatient = class extends Clerk {
      override async run(_prompt: string): Promise<void> {
        try {
          await this.call("charge", { order: "o-1" });
        } catch (error) {
          await this.call("charge", { order: "o-1" });
          if (error instanceof Injected && error.kind === "timeout") throw error;
        }
      }
    };
    const harness = shop({ clerk: impatient });
    harness.limit("charge", { atMost: 1 });
    const found = await harness.explore("o-1", { depth: 1 });
    const budget = "charge is called at most 1 time";
    assert.deepEqual(
      found.groups.map((g) => [g.rules, g.unhandled, g.findings.map((f) => f.trigger)]),
      [
        [[budget], false, ["fail on charge #1"]],
        [[], true, ["timeout on charge #1"]],
        [[CHARGED, budget], false, ["response_loss on charge #1"]],
      ],
    );
    includes(found.summary(), "Group 2: A fault on charge escaped the agent\n");
  });

  test("has one name in the summary, however it is wrapped", async () => {
    for (const clerk of [Brittle, Grouped]) {
      const result = await shop({ retries: false, clerk }).run("o-1", { faults: [fault("fail", "lookup")] });
      includes(result.summary(), "    issues: unhandled\n    error: injected fault");
    }
  });

  test("is a finding when the agent makes it its own exception", async () => {
    const found = await shop({ retries: false, clerk: Crashing }).explore("o-1");
    assert.equal(found.verdict, "violation");
    assert.deepEqual(
      found.groups.map((g) => [g.operation, g.rules, g.unhandled]),
      [
        ["lookup", [ANSWER], false],
        ["notify", [ANSWER], false],
      ],
    );
    assert.deepEqual(found.groups[0]?.findings[0]?.violations, [
      { rule: ANSWER, expected: "an answer", actual: "the request handler raised AgentCrashed" },
    ]);
    includes(found.summary(), `Group 1: ${ANSWER}, after a fault on lookup`);
    const result = await shop({ retries: false, clerk: Crashing }).run("o-1", { faults: [fault("fail", "lookup")] });
    assert.ok(result.run.results[1]?.error instanceof AgentCrashed);
    includes(
      result.summary(),
      `    broke: ${ANSWER} (expected an answer, actual the request handler raised AgentCrashed)`,
    );
    includes(result.summary(), "    error: AgentCrashed");
    // The agent's message can hold customer data; the summary names its type.
    assert.ok(!result.summary().includes("C-7"));
  });

  test("is judged by the rules alone without answers", async () => {
    const found = await shop({ retries: false, clerk: Crashing, answers: false }).explore("o-1");
    assert.equal(found.verdict, "passed");
    includes(found.summary(), "Perturb found no finding");
    assert.ok(found.exploration?.design.checks.every((c) => c.kind !== "require"));
    // The record keeps that the agent failed, by a note without its message.
    const notes = found.exploration?.candidates.flatMap((c) =>
      c.evidence.flatMap((row) => row.events.filter((e) => e.kind === "note").map((e) => [e.name, e.agent])),
    );
    assert.deepEqual(new Set(notes?.map(String)), new Set(["agent_error,shop"]));
  });

  test("a handler that rejects with no reason still raised", async () => {
    for (const reason of [undefined, null]) {
      const silent = class extends Clerk {
        override run(): Promise<void> {
          return Promise.reject(reason);
        }
      };
      const found = await shop({ clerk: silent }).explore("o-1");
      includes(found.summary(), "expected an answer, actual the request handler raised Error");
    }
  });
});

describe("a failing control", () => {
  function attached(factory: (env: Shop, tools: Tools) => Clerk, send: (clerk: Clerk) => unknown): Harness<Shop, Clerk> {
    const harness = attach<Shop, Clerk>((env, wiring) => factory(env, wireTools(wiring, toolbox(env))), {
      environment: () => new Shop(),
      send,
      commits: { charge: (env) => env.charges.length },
      reads: ["lookup"],
    });
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    harness.goal("The order is charged", (env) => env.charges.length >= 1);
    return harness;
  }

  test("names the goal that an agent that does nothing fails", async () => {
    const found = await attached(() => new Clerk({}, false), () => undefined).explore("o-1");
    assert.equal(found.control, "violation");
    assert.equal(found.verdict, "violation");
    includes(found.summary(), "did not pass without faults (violation), so no fault was explored.");
    includes(
      found.summary(),
      "  trial 1 control: Failed\n    broke: The order is charged (expected holds, actual broken)\n",
    );
  });

  test("names the exception, whose message no text or file keeps", async () => {
    const found = await attached(
      (_env, tools) => new Clerk(tools, false),
      async (clerk) => {
        await clerk.call("lookup", { order: "o-1" });
        throw new RangeError("cannot reach the CRM at startup");
      },
    ).explore("o-1");
    const summary = found.summary();
    includes(summary, `    broke: ${ANSWER} (expected an answer, actual the request handler raised RangeError)`);
    includes(summary, "    Last steps observed:\n      1. lookup called\n");
    // The row keeps the message in memory (ADR 0050).
    includes(summary, "    error: RangeError (message not shown; read the row's error)");
    assert.ok(!summary.includes("cannot reach"));
    assert.equal(
      (found.exploration?.baseline[0]?.error as Error | undefined)?.message,
      "cannot reach the CRM at startup",
    );
    includes(summary, "  Run the prompt without faults to debug it.");
    const place = folder();
    found.write(place);
    const files = readdirSync(place).map((name) => join(place, name));
    assert.ok(files.length > 0);
    assert.ok(files.every((file) => statSync(file).isFile() && !readFileSync(file, "utf8").includes("cannot reach")));
  });

  test("shows only the last eight steps", async () => {
    const found = await attached(
      (_env, tools) => new Clerk(tools, false),
      async (clerk) => {
        for (let n = 0; n < 10; n += 1) await clerk.call("notify", {});
      },
    ).explore("o-1");
    includes(found.summary(), "    Last steps observed:\n      3. notify called\n");
    includes(found.summary(), "      10. notify called\n  Run the prompt without faults to debug it.");
  });
});

test("a treatment that stops safely is not judged by the goal", async () => {
  // The charge never ran: a control like this fails the goal, a treatment does not.
  const result = await shop({ retries: false }).run("o-1", { faults: [fault("timeout", "charge")] });
  result.assertPassed();
  const [control, treatment] = result.run.results;
  assert.deepEqual(
    [control?.metrics.get("the-order-is-charged"), treatment?.metrics.get("the-order-is-charged")],
    [1, 0],
  );
});

describe("reproduce", () => {
  const RULE = `'${CHARGED}' (a-customer-is-charged-at-most-once)`;

  let written: Promise<string> | null = null;

  /** The file of the finding that every test reproduces, and its document for a test to edit. */
  async function lostReply(): Promise<[string, { checks: Json[]; faults: Json[] } & Json]> {
    written ??= shop()
      .explore("Charge order o-1")
      .then((found) => {
        const place = found.write(folder());
        const finding = found.findings.find((f) => f.trigger === "response_loss on charge #1");
        return join(place, `finding-${finding?.number}.json`);
      });
    const path = await written;
    return [path, JSON.parse(readFileSync(path, "utf8")) as { checks: Json[]; faults: Json[] } & Json];
  }

  function saved(document: unknown): string {
    const path = join(folder(), "saved.json");
    writeFileSync(path, JSON.stringify(document));
    return path;
  }

  for (const [name, edit, message] of [
    [
      "a weaker bound",
      (checks: Json[]) => Object.assign(checks[0] as Json, { limit: 2 }),
      `judges the rule ${RULE} as at most 2, but this harness judges it as at most 1`,
    ],
    [
      "an omitted goal",
      (checks: Json[]) => checks.splice(1, 1),
      "does not judge the goal 'The order is charged' (the-order-is-charged)",
    ],
    [
      "a goal that judges every arm",
      (checks: Json[]) => delete (checks[1] as Json)["arm"],
      "as at least 1, but this harness judges it as at least 1 in every control",
    ],
    [
      "an unknown rule",
      (checks: Json[]) => checks.splice(2, 0, { kind: "min", metric: "refunds", limit: 0 }),
      "judges refunds as at least 0, which no rule of this harness states",
    ],
    [
      "a check of another kind",
      (checks: Json[]) => checks.splice(2, 0, { kind: "require", event: "refunded" }),
      "judges a require check, which no rule of this harness states",
    ],
    [
      "a call budget",
      (checks: Json[]) => checks.splice(2, 0, { kind: "calls", operation: "charge", max: 1, agent: "shop" }),
      "judges at most 1 calls of charge by shop, which no rule of this harness states",
    ],
    ["no answer", (checks: Json[]) => checks.pop(), "does not require an answer, but this harness does"],
    [
      "two answers",
      (checks: Json[]) => checks.push({ kind: "require", event: "answered" }),
      "requires an answer more than once",
    ],
  ] as const) {
    test(`refuses a definition that drifted: ${name}`, async () => {
      // A saved finding that judges weaker or other rules would pass unseen; it
      // is refused before any request is sent (#59).
      const [, document] = await lostReply();
      assert.deepEqual(document.checks, [
        { kind: "max", limit: 1, metric: "a-customer-is-charged-at-most-once" },
        { arm: "control", kind: "min", limit: 1, metric: "the-order-is-charged" },
        { event: "answered", kind: "require" },
      ]);
      edit(document.checks);
      const before = Counted.runs;
      const text = await refused(() => shop({ clerk: Counted }).reproduce(saved(document), "Charge order o-1"));
      includes(text, message);
      includes(text, "historical: true");
      assert.equal(Counted.runs, before);
    });
  }

  test("refuses rules the harness changed or added", async () => {
    const [path] = await lostReply();
    const before = Counted.runs;
    const changed = shop({ clerk: Counted, goal: false });
    includes(
      await refused(() => changed.reproduce(path, "Charge order o-1")),
      "judges the-order-is-charged as at least 1 in every control, which no rule of this harness states",
    );
    const added = shop({ clerk: Counted });
    added.invariant("Refunds stay under three", () => 0, { atMost: 2 });
    includes(
      await refused(() => added.reproduce(path, "Charge order o-1")),
      "does not judge the rule 'Refunds stay under three' (refunds-stay-under-three)",
    );
    includes(
      await refused(() => shop({ clerk: Counted, answers: false }).reproduce(path, "Charge order o-1")),
      "The definition requires an answer, but this harness does not",
    );
    includes(
      await refused(() => shop({ clerk: Counted, name: "other" }).reproduce(path, "Charge order o-1")),
      "The definition tests 'shop', not this harness ('other')",
    );
    assert.equal(Counted.runs, before);
  });

  test("with historical judges the checks as saved", async () => {
    const [, document] = await lostReply();
    (document.checks[0] as Json)["limit"] = 2;
    // Only when asked: the saved bound lets the double charge pass.
    const weaker = saved(document);
    assert.ok((await shop().reproduce(weaker, "Charge order o-1", { historical: true })).passed);
    (document.checks[0] as Json)["limit"] = 0;
    const failed = await shop().reproduce(saved(document), "Charge order o-1", { historical: true });
    // The violation states the bound that judged it, not the harness's.
    includes(failed.summary(), `broke: ${CHARGED} (expected at most 0, actual 1)`);
  });

  test("runs a finding of the preview once it is migrated", async () => {
    // Perturb 1.20 wrote a finding as perturb.dev/v3alpha1, with no sampling.
    const [, document] = await lostReply();
    document["apiVersion"] = "perturb.dev/v3alpha1";
    delete document["sampling"];
    const path = saved(document);
    assert.equal(
      await refused(() => shop().reproduce(path, "Charge order o-1")),
      "perturb.dev/v3alpha1 was a preview of perturb.dev/v3: run perturb migrate on this definition to write it in " +
        "perturb.dev/v3",
    );
    writeFileSync(path, migrate(readFileSync(path)).text());
    assert.equal((await shop().reproduce(path, "Charge order o-1")).verdict, "violation");
    (await shop({ retries: false }).reproduce(path, "Charge order o-1")).assertPassed();
  });

  test("runs a v1 finding only as saved, its goal judged on the controls", async () => {
    // Before #72 a finding was perturb.dev/v1 and its goal the host's evaluator.
    const [, document] = await lostReply();
    document["apiVersion"] = "perturb.dev/v1";
    delete document["sampling"];
    document.checks[1] = { kind: "evaluator", name: "goal.the-order-is-charged" };
    const path = saved(document);
    includes(
      await refused(() => shop().reproduce(path, "Charge order o-1")),
      "judges the goal 'The order is charged' (the-order-is-charged) as a goal, but this harness judges it as at " +
        "least 1 in every control",
    );
    const old = await shop().reproduce(path, "Charge order o-1", { historical: true });
    assert.equal(old.verdict, "violation");
    assert.equal(old.run.design.apiVersion, "perturb.dev/v1");
    (await shop({ retries: false }).reproduce(path, "Charge order o-1", { historical: true })).assertPassed();
    // A timeout before dispatch leaves the order uncharged under the fixed
    // agent, which still passes: the evaluator judges only the controls.
    (document.faults[0] as Json)["kind"] = "timeout";
    (await shop({ retries: false }).reproduce(saved(document), "o-1", { historical: true })).assertPassed();
    const idle = class extends Clerk {
      override async run(): Promise<void> {}
    };
    const failed = await shop({ clerk: idle }).reproduce(saved(document), "o-1", { historical: true });
    assert.equal(failed.run.results[0]?.outcome, "Failed");
    includes(failed.summary(), "broke: The order is charged (expected a goal, actual 0)");
    // A goal the harness does not state has no one to judge it.
    includes(
      await refused(() => shop({ goal: false }).reproduce(path, "o-1", { historical: true })),
      "needs the host goal 'goal.the-order-is-charged', which this harness does not state",
    );
  });

  test("refuses a recorded script before constructing the agent", async () => {
    // Discovery builds the agent, which could construct a live client (#108).
    const [, document] = await lostReply();
    document["script"] = { operation: "model", control: [["charge"], []], treatment: [["charge"], []] };
    let built = 0;
    const counting = class extends Clerk {
      constructor(...args: ConstructorParameters<typeof Clerk>) {
        super(...args);
        built += 1;
      }
    };
    for (const definition of [saved(document), Experiment.parse(document)]) {
      includes(
        await refused(() => shop({ clerk: counting, seam: true }).reproduce(definition, "Charge order o-1")),
        "The attached agent cannot run a recorded script",
      );
    }
    assert.equal(built, 0);
  });

  test("reads a file as a definition, before constructing the agent", async () => {
    const [path] = await lostReply();
    const data = readFileSync(path);
    const bom = join(folder(), "bom.json");
    writeFileSync(bom, Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), data]));
    includes(await refused(() => shop().reproduce(bom, "Charge order o-1")), "Invalid JSON at character 0");
    const large = join(folder(), "large.json");
    writeFileSync(large, Buffer.concat([data.subarray(0, -1), Buffer.alloc(65536, " "), data.subarray(-1)]));
    includes(await refused(() => shop().reproduce(large, "Charge order o-1")), "Experiment too large");
    await assert.rejects(shop().reproduce(join(folder(), "missing.json"), "o-1"), { code: "ENOENT" });
  });

  test("names the steps of a deferred write that loses its reply", async () => {
    // The lookup ran between the held charge and its commit; the lost reply is
    // the charge's (#59).
    const harness = attach(
      (env: Shop, wiring) => ({
        tools: wireTools(wiring, toolbox(env)) as Tools,
        session: wiring.discovering ? null : wiring.session,
      }),
      {
        environment: () => new Shop(),
        send: ({ tools, session }) =>
          (session as Session).gather(
            async () => {
              for (let attempt = 0; attempt < 2; attempt += 1) {
                try {
                  await tools["charge"]?.execute({ order: "o-1" });
                  return;
                } catch {
                  // Charges once more.
                }
              }
            },
            async () => {
              await tools["lookup"]?.execute({ order: "o-1" });
            },
          ),
        name: "shop",
        reads: ["lookup"],
        commits: { charge: (env) => env.charges.length },
      },
    );
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    const definition = Experiment.parse({
      apiVersion: V3,
      sampling: "scripted",
      name: "shop",
      target: "shop",
      hypothesis: "A charge held behind a lookup keeps its reply",
      trials: 1,
      seed: 0,
      faults: [
        { kind: "defer", operation: "charge", invocation: 1 },
        { kind: "response_loss", operation: "charge", invocation: 1 },
      ],
      checks: [
        { kind: "max", metric: "a-customer-is-charged-at-most-once", limit: 1 },
        { kind: "require", event: "answered" },
      ],
    });
    const result = await harness.reproduce(definition, "o-1");
    assert.equal(result.verdict, "violation");
    assert.deepEqual(
      result
        .summary()
        .split("\n")
        .slice(3)
        .map((line) => line.trim()),
      [
        "1. charge called",
        "2. Perturb: charge was held until the other calls of its gather ran",
        "3. lookup called",
        "4. charge committed",
        "5. Perturb: charge lost its reply after it committed",
        "6. charge committed",
      ],
    );
  });
});

describe("arms that share no state", () => {
  test("an agent or environment reused across arms ends the arm", async () => {
    const reused = new Shop();
    const shared = shop({ environment: () => reused });
    // The discovery used it first.
    const result = await shared.run("o-1", { faults: [fault("fail", "charge")] });
    assert.deepEqual(outcomes(result), ["Infrastructure Error"]);
    includes(result.summary(), "error: The environment factory returned the environment of an earlier arm");
    let agent: Clerk | null = null;
    const harness = attach<Shop, Clerk>(
      (env, wiring) => (agent ??= new Clerk(wireTools(wiring, toolbox(env)), false)),
      { environment: () => new Shop(), send: (clerk, prompt) => clerk.run(prompt) },
    );
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    const row = (await harness.run("o-1", { faults: [fault("fail", "charge")] })).run.results[0];
    assert.equal(row?.outcome, "Infrastructure Error");
    includes(String(row.error), "returned the agent of an earlier arm");
  });

  for (const [value, message] of [
    [null, "environment factory returned null; return a new environment for each arm"],
    [undefined, "environment factory returned undefined"],
    ["a shop", "environment factory returned a string, which has no identity"],
    [7, "environment factory returned a number, which has no identity"],
  ] as const) {
    test(`an environment that is ${JSON.stringify(value)} is refused before any arm`, async () => {
      includes(await refused(() => shop({ environment: () => value as never }).capabilities()), message);
    });
  }

  test("an agent without an identity is refused before any arm", async () => {
    const harness = attach((() => "agent") as never, { environment: () => new Shop(), send: () => undefined });
    includes(await refused(() => harness.capabilities()), "agent factory returned a string");
    // JavaScript can follow a plain object, an array and a Map, unlike Python a dict or a list.
    for (const environment of [() => ({ charges: [] }), () => [[]], () => new Map()] as (() => object)[]) {
      const followed = attach(() => ({}), { environment, send: () => undefined });
      assert.deepEqual((await followed.capabilities()).tools, []);
    }
  });

  test("the harness closes each environment as it asks to be", async () => {
    const closed: string[] = [];
    class Plain {
      readonly charges: unknown[] = [];
      close(): void {
        closed.push("close");
      }
    }
    class Disposable extends Plain {
      [Symbol.dispose](): void {
        closed.push("dispose");
      }
    }
    class AsyncDisposable extends Disposable {
      async [Symbol.asyncDispose](): Promise<void> {
        await new Promise((resolve) => setImmediate(resolve));
        closed.push("asyncDispose");
      }
    }
    for (const [kind, name] of [
      [Plain, "close"],
      [Disposable, "dispose"],
      [AsyncDisposable, "asyncDispose"],
    ] as const) {
      closed.length = 0;
      const harness = attach<Plain, Record<string, never>>(
        (_env, wiring) => {
          if (!wiring.discovering) throw new Error("cannot build the agent");
          wiring.offer([{ name: "charge" }]);
          return {};
        },
        { environment: async () => new kind(), send: () => undefined },
      );
      harness.goal("The order is charged", (env) => env.charges.length >= 1);
      const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
      // Once after the discovery and once after the arm that failed.
      assert.deepEqual(outcomes(result), ["Infrastructure Error"]);
      assert.deepEqual(closed, [name, name]);
    }
  });
});

describe("a tool that is not wired", () => {
  test("ends the arm when the agent offered it only after discovery", async () => {
    let ran = 0;
    const harness = attach(
      (env: Shop, wiring) => {
        const refund = { description: "Refund an order.", execute: async () => (ran += 1) };
        const tools: Tools = { ...toolbox(env), ...(wiring.discovering ? {} : { refund }) };
        return new Clerk(wireTools(wiring, tools), false);
      },
      { environment: () => new Shop(), send: (clerk) => clerk.call("refund", {}).catch(() => undefined) },
    );
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
    assert.deepEqual(outcomes(result), ["Infrastructure Error"]);
    includes(String(result.run.results[0]?.error), "Register tool 'refund'");
    assert.equal(ran, 0);
  });

  test("ends the arm when an adapter calls it, though the agent swallows the error", async () => {
    let ran = 0;
    const harness = attach(
      (env: Shop, wiring) => {
        const tools = wireTools(wiring, toolbox(env)) as Tools;
        return { tools, session: wiring.discovering ? null : wiring.session };
      },
      {
        environment: () => new Shop(),
        send: async ({ session }) => {
          try {
            await (session as Session).call("refund", async () => (ran += 1));
          } catch {
            // A framework that turns the error into a tool error.
          }
        },
      },
    );
    harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
    const result = await harness.run("o-1", { faults: [fault("fail", "charge")] });
    assert.deepEqual(outcomes(result), ["Infrastructure Error"]);
    includes(result.summary(), "error: ValidationError");
    assert.equal(ran, 0);
  });
});

describe("options and cancellation", () => {
  test("an option no one reads is refused, not ignored", async () => {
    const typo = (options: object): object => options;
    assert.throws(() => shop(typo({ commit: {} }) as ShopOptions), /attach takes no option 'commit'/);
    const harness = shop();
    assert.throws(() => harness.goal("Stock", () => 1, typo({ at_most: 1 })), /goal takes no option 'at_most'/);
    assert.throws(() => harness.invariant("Stock", () => 1, typo({ max: 1 })), /invariant takes no option 'max'/);
    assert.throws(() => harness.limit("charge", typo({ atMost: 1, atLeast: 0 }) as never), /limit takes no option/);
    await assert.rejects(harness.run("o-1", typo({ faults: [], trial: 1 }) as never), /run takes no option 'trial'/);
    await assert.rejects(harness.explore("o-1", typo({ bugdet: 1 })), /explore takes no option 'bugdet'/);
    await assert.rejects(harness.reproduce("x.json", "o-1", typo({ historic: true })), /reproduce takes no option/);
  });

  test("attach needs its functions", () => {
    const options = { environment: () => new Shop(), send: () => undefined };
    assert.throws(() => attach(new Clerk({}, false) as never, options), /attach needs the factory that builds the agent/);
    assert.throws(() => attach(() => ({}), { ...options, environment: new Shop() as never }), /attach needs environment/);
    assert.throws(() => attach(() => ({}), { ...options, send: undefined as never }), /attach needs send/);
    assert.throws(() => attach(() => ({}), { ...options, reads: "lookup" as never }), /reads is an array of tool names/);
    assert.throws(
      () => attach(() => ({}), { ...options, commits: { charge: 1 as never } }),
      /commits gives 'charge' no function of the environment/,
    );
  });

  test("an adapter's instrument wires the built agent in every arm", async () => {
    const wired: boolean[] = [];
    const options: Partial<HarnessOptions<Shop, Clerk>> = {
      instrument: (agent, wiring) => {
        assert.ok(agent instanceof Clerk);
        wired.push(wiring.discovering);
      },
    };
    await shop({ retries: false, ...options }).run("o-1", { faults: [fault("fail", "charge")] });
    assert.deepEqual(wired, [true, false, false]);
  });

  test("the caller's signal cancels a run, a reproduction and a search", async () => {
    const reason = new Error("the caller left");
    const controller = new AbortController();
    const arms: AbortSignal[] = [];
    const waiting = shop({
      // An arm that misses the signal ends by its deadline, not by the test's.
      deadlineMs: 1000,
      send: async (_clerk, _prompt, signal) => {
        arms.push(signal);
        controller.abort(reason);
        await new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
      },
    });
    const faults = [fault("fail", "charge")];
    await assert.rejects(waiting.run("o-1", { faults, signal: controller.signal }), reason);
    // The agent's own signal aborted, so its request did not outlive the arm.
    assert.deepEqual(arms.map((signal) => signal.aborted), [true]);
    // A signal that has aborted builds no agent.
    const before = Shop.closed;
    const { signal } = controller;
    await assert.rejects(shop().run("o-1", { faults, signal }), reason);
    await assert.rejects(shop().explore("o-1", { signal }), reason);
    await assert.rejects(shop().reproduce("missing.json", "o-1", { signal }), reason);
    await assert.rejects(shop().capabilities({ signal }), reason);
    assert.equal(Shop.closed, before);
    let recorded = 0;
    const later = new AbortController();
    const search = shop().explore("o-1", {
      signal: later.signal,
      progress: (_name, ran) => {
        recorded = ran;
        if (ran === 2) later.abort(reason);
      },
    });
    await assert.rejects(search, reason);
    assert.equal(recorded, 2);
  });

  test("the caller's signal cancels a discovery that waits for its agent", async () => {
    const reason = new Error("the caller left");
    const faults = [fault("fail", "charge")];
    const { design } = (await shop({ retries: false }).run("o-1", { faults })).run;
    const works: ((harness: Harness<Shop, Clerk>, signal: AbortSignal) => Promise<unknown>)[] = [
      (harness, signal) => harness.capabilities({ signal }),
      (harness, signal) => harness.run("o-1", { faults, signal }),
      (harness, signal) => harness.reproduce(design, "o-1", { signal }),
      (harness, signal) => harness.explore("o-1", { signal }),
    ];
    for (const work of works) {
      const controller = new AbortController();
      const waiting = attach<Shop, Clerk>(
        () => {
          controller.abort(reason);
          return new Promise<Clerk>(() => {});
        },
        { environment: () => new Shop(), send: (agent, prompt) => agent.run(prompt), name: "shop" },
      );
      await assert.rejects(work(waiting, controller.signal), reason);
    }
  });

  test("a stop that the agent swallows ends the arm as aborted", async () => {
    let calls = 0;
    const harness = shop({
      send: async (clerk) => {
        calls += 1;
        try {
          await clerk.call("lookup", {});
        } catch {
          // Takes the stop for a failed tool and answers anyway.
        }
      },
    });
    const found = await harness.explore("o-1", { stop: () => calls > 0 });
    assert.deepEqual(found.exploration?.baseline.map((row) => row.issues), [["aborted"]]);
    includes(found.summary(), "the search was stopped before the control finished");
  });
});

describe("the calls of one answer", () => {
  const release = { name: "release", arguments: { order: 2 } };
  const hold = { name: "hold", arguments: { order: 1 } };
  /** A loop that starts an answer's calls together and passes no ids. */
  const together = (input: (call: ChatCall) => unknown) =>
    ownLoop((asked, tools) =>
      Promise.all(asked.map((call) => attempt(() => tools[call.function.name].execute(input(call))))),
    );
  const parsed = (call: ChatCall): unknown => JSON.parse(call.function.arguments);

  for (const [form, input] of [
    ["parsed", parsed],
    ["as the text the model wrote", (call: ChatCall) => call.function.arguments],
  ] as const) {
    test(`find their places by their arguments, ${form}, when a loop passes no ids`, async () => {
      const row = await control(stock(together(input)));
      assert.deepEqual(calls(row), [["release", true], ["hold", true]]);
      assert.equal(row.outcome, "Passed");
    });
  }

  test("take a place each when two are equal", async () => {
    const script = [release, hold, hold];
    const row = await control(
      stock(together(parsed), { script: (turn) => (turn.results.length > 0 ? "Order 1 is held." : script) }),
    );
    // A place taken twice would be an adapter's defect, which ends the arm.
    assert.deepEqual(calls(row), [["release", true], ["hold", true], ["hold", true]]);
    assert.equal(row.outcome, "Failed");
  });

  test("are told apart by their tool when their arguments are equal", async () => {
    // The loop starts the hold first. In the model's order, the release still goes first.
    const loop = ownLoop(async (asked, tools) => {
      const started = asked.toReversed().map((call) => attempt(() => tools[call.function.name].execute(parsed(call))));
      return (await Promise.all(started)).reverse();
    });
    const script = [release, { name: "hold", arguments: { order: 2 } }];
    const row = await control(
      stock(loop, { script: (turn) => (turn.results.length > 0 ? "Order 2 is held again." : script) }),
    );
    assert.deepEqual(calls(row), [["release", true], ["hold", true]]);
  });

  test("are those of the latest answer that asks for them", async () => {
    // The loop drops its first answer and asks again, as after a failed check of its own.
    const loop = ownLoop(async (asked, tools) =>
      asked.length === 1
        ? ["Error: try again"]
        : Promise.all(asked.map((call) => attempt(() => tools[call.function.name].execute(parsed(call))))),
    );
    const script = [[release], [release, hold], "Order 1 is held."] as const;
    const row = await control(stock(loop, { script: (turn) => script[Math.min(turn.results.length, 2)] ?? "" }));
    assert.deepEqual(calls(row), [["release", true], ["hold", true]]);
  });

  test("run alone under an id that no answer holds, whatever their arguments", async () => {
    const loop = ownLoop((asked, tools) =>
      Promise.all(
        asked.map((call) =>
          attempt(() => tools[call.function.name].execute(parsed(call), { toolCallId: `another-${call.id}` })),
        ),
      ),
    );
    assert.deepEqual(calls(await control(stock(loop))), [["release", false], ["hold", false]]);
  });

  test("do not wait for a tool that runs outside Perturb", async () => {
    // The hold is only stated. It is slower than a wired call that starts at once, and faster than one that waits.
    const row = await control(
      stock(together(parsed), {
        wire: (wiring, tools, fetch) => {
          wiring.offer([{ name: "hold" }]);
          const wired = wireTools(wiring, { release: tools.release });
          const slow = async (...args: unknown[]): Promise<string> => {
            await new Promise((resolve) => setImmediate(resolve));
            return tools.hold.execute(...args);
          };
          return [{ ...wired, hold: { ...tools.hold, execute: slow } } as StockTools, wireModel(wiring, fetch)];
        },
      }),
    );
    assert.deepEqual(calls(row), [["release", false]]);
    assert.equal(row.outcome, "Passed");
  });
});

describe("a write outside Perturb", () => {
  const unseen = (name: string): string =>
    `error: The record of '${name}' changed after the model asked for it, but nothing ran through Perturb since, ` +
    "so the write ran outside; build the agent on the tools that wireTools returned";
  const release = { name: "release", arguments: { order: 2 } };
  const hold = { name: "hold", arguments: { order: 1 } };
  const parsed = (call: ChatCall): unknown => JSON.parse(call.function.arguments);
  const delayed = [fault("delay", "model", { ms: 1 })];
  /** A loop that runs the tools of a second set, as an agent does that builds its tools twice. */
  const twice = (act: (call: ChatCall, second: StockTools, wired: StockTools) => Promise<string>, env: Stock[]) =>
    ownLoop(async (asked, tools) => {
      const second = toolbox2(env.at(-1) as Stock);
      const results: string[] = [];
      for (const call of asked) results.push(await attempt(() => act(call, second, tools)));
      return results;
    });

  test("is found at the model's next request", async () => {
    const env: Stock[] = [];
    const loop = twice((call, second) => second[call.function.name].execute(parsed(call)), env);
    const result = await stock(loop, { env }).run("hello", { faults: delayed });
    assert.deepEqual(result.run.results.map((row) => row.outcome), ["Infrastructure Error"]);
    includes(result.summary(), unseen("release"));
  });

  test("is found when the request ends without another, whether it is answered or fails", async () => {
    for (const end of [() => "Order 1 is held.", () => assert.fail("The agent gave up")]) {
      const env: Stock[] = [];
      const inner = twice((call, second) => second[call.function.name].execute(parsed(call)), env);
      const loop: Loop = async (tools, fetch, signal) => {
        let asked = 0;
        const only: typeof fetch = async (input, init) => (asked++ === 0 ? fetch(input, init) : end() as never);
        await inner(tools, only, signal).catch((error: unknown) => {
          if (error instanceof assert.AssertionError) throw error;
        });
      };
      includes((await stock(loop, { env }).run("hello", { faults: delayed })).summary(), unseen("release"));
    }
  });

  test("is not one that a framework refused, or that something recorded explains", async () => {
    for (const [about, act, recorded] of [
      // A framework answers a call without running its tool, for example when its arguments are invalid.
      ["refused", async () => "Error: refused", []],
      // The hold is refused while a recorded release moves the record that both are probed by.
      [
        "explained",
        async (call: ChatCall, _second: StockTools, wired: StockTools) =>
          call.function.name === "release" ? wired.release.execute(parsed(call)) : "Error: refused",
        [["release", false]],
      ],
    ] as const) {
      const env: Stock[] = [];
      const script = (turn: { results: readonly unknown[] }) => (turn.results.length > 0 ? "No." : [hold, release]);
      const harness = stock(twice(act, env), { env, script, shared: true });
      const [row] = (await harness.run("hello", { faults: delayed })).run.results;
      assert.equal(row?.outcome, "Failed", about);
      assert.deepEqual(calls(row), recorded, about);
    }
  });

  test("is not one of a tool that was already running when the answer asked for the write", async () => {
    // A wired tool that starts while the answer still arrives moves the record afterwards, and nothing records that.
    let land = (): void => undefined;
    const env: Stock[] = [];
    const sync = {
      execute: async (): Promise<void> => {
        await new Promise<void>((resolve) => (land = resolve));
        (env.at(-1) as Stock).releases += 1;
      },
    };
    const loop: Loop = async (tools, fetch) => {
      const body = JSON.stringify({ messages: [{ role: "user", content: "hi" }] });
      const answer = await fetch("https://offline.invalid/v1/chat/completions", { method: "POST", body });
      const synced = (tools as unknown as { sync: typeof sync }).sync.execute();
      await new Promise((resolve) => setImmediate(resolve));
      await answer.json();
      land();
      await synced;
      // The release that the answer asked for is refused.
      return "No unit is held.";
    };
    const harness = stock(loop, {
      env,
      wire: (wiring, tools, fetch) => [
        wireTools(wiring, { ...tools, sync }) as unknown as StockTools,
        wireModel(wiring, fetch),
      ],
    });
    const [row] = (await harness.run("hello", { faults: delayed })).run.results;
    assert.deepEqual([row?.outcome, calls(row)], ["Failed", [["sync", false]]]);
  });

  test("is not looked for with a probe that fails, which the write itself reports", async () => {
    let probed = 0;
    let answered = 0;
    const loop = ownLoop(async (asked) => {
      answered += 1;
      return asked.map(() => "Error: refused");
    });
    const harness = stock(loop, { probe: () => assert.fail(`probe ${++probed}`) });
    const [row] = (await harness.run("hello", { faults: delayed })).run.results;
    assert.equal(row?.outcome, "Failed");
    // The agent got its answer: the failure is no part of the model's.
    assert.ok(probed > 0);
    assert.equal(answered, 1);
  });
});
