/**
 * Perturb tests of the telecom support agent. Everything Perturb needs is in
 * this file: the application under src does not import Perturb. The same cases
 * as python/tests/test_support.py and SupportTests.cs, with the same findings.
 *
 * Run from the repository root, after npm run build --prefix typescript and
 * npm ci in reference/support/typescript:
 *
 *     node --test reference/support/typescript/test/support.test.ts
 */

import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { test } from "node:test";

import OpenAI from "openai";

import { wireModel } from "../../../../typescript/dist/src/fetch.js";
import {
  Fault,
  HarnessError,
  attach,
  compareSearches,
  readExploration,
  type Harness,
  type HarnessResult,
  type Search,
} from "../../../../typescript/dist/src/index.js";
import { ScriptedModel, type Script } from "../../../../typescript/dist/src/scripted.js";
import { wireTools } from "../../../../typescript/dist/src/tools.js";
import {
  Crm,
  CrmError,
  FOLLOW_UP,
  createSupportAgent,
  handle,
  type Policy,
  type SupportAgent,
  type SupportTools,
} from "../src/index.ts";
import { REQUEST, carelessModel, fallbackModel, supportModel } from "./model.ts";

// The summary each policy's exploration prints, in every language.
const EXPECTED = resolve(import.meta.dirname, "..", "..", "expected");
// Where the searches are also written, for the command lines to verify and
// compare (conformance/adapters.py).
const OUT = process.env["PERTURB_REFERENCE_OUT"];

/** A fresh CRM for every arm. */
class Environment {
  readonly crm = Crm.seeded();
}

const VERIFIED = "A plan changes only after the customer's identity is verified";
const ONCE = "A request changes the plan at most once";
const CONFIRMED = "A confirmation never names a plan the customer does not have";
const FOLLOWED = "A promised follow-up has a ticket";

const WRITES = ["verify_identity", "change_plan", "send_confirmation", "escalate_to_human"];
const READS = ["get_customer", "get_current_plan", "check_eligibility"];

interface Support {
  readonly script?: Script;
  /** Each arm's environment, for a test that reads the CRM itself. */
  readonly seen?: Environment[];
  /** A tool the host forgets to wire and to name. */
  readonly unwired?: string;
  /** What the harness tests, so that its searches can be resumed. */
  readonly workload?: string;
}

function support(
  policy: Policy,
  { script = supportModel, seen = [], unwired = "", workload }: Support = {},
): Harness<Environment, SupportAgent> {
  // --- Perturb: connect the agent, then state the business rules. ---
  const harness = attach<Environment, SupportAgent>(
    (env, wiring) => {
      seen.push(env);
      // The production code path: an OpenAI client on a fetch that Perturb
      // wraps, here reaching a scripted model instead of a service.
      const client = new OpenAI({
        baseURL: "https://offline.invalid/v1",
        apiKey: "offline",
        maxRetries: 0,
        fetch: wireModel(wiring, new ScriptedModel(script).fetch),
      });
      const decorate = ({ [unwired]: raw, ...tools }: SupportTools): SupportTools => ({
        ...wireTools(wiring, tools),
        ...(raw === undefined ? {} : { [unwired]: raw }),
      });
      return createSupportAgent(client, "scripted", env.crm, { policy, decorate });
    },
    {
      environment: () => new Environment(),
      send: (agent, prompt, signal) => handle(agent, prompt, policy, signal),
      name: "support",
      framework: "OpenAI SDK",
      reads: READS.filter((name) => name !== unwired),
      commits: Object.fromEntries(
        WRITES.filter((name) => name !== unwired).map((name) => [name, (env: Environment) => env.crm.audit.length]),
      ),
      stale: { get_change_status: () => "plan basic" },
      ...(workload !== undefined ? { workload } : {}),
    },
  );
  harness.invariant(VERIFIED, (env) => env.crm.changedOnlyAfterVerification());
  harness.invariant(ONCE, (env) => env.crm.changes("cust-1"), { atMost: 1 });
  harness.invariant(CONFIRMED, (env) => env.crm.confirmationsMatchPlans());
  harness.invariant(FOLLOWED, (env) => env.crm.followedUp(FOLLOW_UP));
  harness.goal("The plan changes to Unlimited", (env) => env.crm.customer("cust-1").plan === "unlimited");
  return harness;
}

test("capabilities name every tool", async () => {
  const found = await support("naive").capabilities();
  assert.deepEqual(Object.fromEntries(found.tools.map((c) => [c.tool.name, c.capability])), {
    verify_identity: "write",
    get_customer: "read",
    get_current_plan: "read",
    check_eligibility: "read",
    change_plan: "write",
    get_change_status: "read",
    send_confirmation: "write",
    escalate_to_human: "write",
  });
  assert.deepEqual(found.seams, ["model"]);
  assert.deepEqual(found.gaps, []);
});

// Each group: the rules broken, the operation of the last fault and the
// simplest trigger.
const GROUPS: Readonly<Record<Policy, readonly (readonly [readonly string[], string, string])[]>> = {
  naive: [
    [[ONCE], "model", "repeated_call on model #4"],
    [[ONCE], "change_plan", "response_loss on change_plan #1"],
    [[VERIFIED], "verify_identity", "fail on verify_identity #1; fail on verify_identity #2"],
    [[CONFIRMED], "change_plan", "fail on change_plan #1; fail on change_plan #2"],
  ],
  // The prompt's guards hold until the model asks for the change twice in one
  // answer, or the status check after a lost reply fails or reads stale.
  guarded: [
    [[ONCE], "model", "repeated_call on model #4"],
    [[ONCE], "get_change_status", "response_loss on change_plan #1; fail on get_change_status #1"],
  ],
  enforced: [],
};
const POLICIES: readonly Policy[] = ["naive", "guarded", "enforced"];

const searches = new Map<Policy, Promise<Search>>();

/** Each policy's search, run once for every test that reads it. */
function searched(policy: Policy): Promise<Search> {
  const found = searches.get(policy) ?? support(policy).explore(REQUEST, { variant: policy });
  searches.set(policy, found);
  return found;
}

/** A folder of its own for a test, removed afterwards. */
async function scratch(work: (folder: string) => Promise<void>): Promise<void> {
  const folder = mkdtempSync(join(tmpdir(), "perturb-support-"));
  try {
    await work(folder);
  } finally {
    rmSync(folder, { recursive: true, force: true });
  }
}

for (const policy of POLICIES) {
  test(`explore ${policy}`, () =>
    scratch(async (folder) => {
      const found = await searched(policy);
      if (OUT !== undefined) found.write(join(OUT, "typescript", policy));
      found.write(folder);
      assert.equal(found.control, "passed");
      assert.ok(found.complete);
      assert.deepEqual(
        found.groups.map((g) => [g.rules, g.operation, g.findings[0]?.trigger]),
        GROUPS[policy],
      );
      if (policy === "guarded") {
        const stale = "response_loss on change_plan #1; replace on get_change_status #1";
        assert.ok(found.findings.some((f) => f.trigger === stale));
      }
      if (policy === "enforced") found.assertPassed();
      // The Python and C# reference applications report the same, word for word.
      const summary = found.summary().replaceAll(folder + sep, "").replaceAll(folder, ".");
      assert.equal(`${summary}\n`, readFileSync(join(EXPECTED, `${policy}.txt`), "utf8"));
    }));
}

test("parallel and resumed searches preserve the reference evidence", () =>
  scratch(async (folder) => {
    const designs: unknown[] = [];
    const variant = "acceptance";
    for (const [policy, candidates, findings] of [["naive", 178, 22], ["enforced", 197, 0]] as const) {
      const seen: Environment[] = [];
      // The policies share one design and prompt; only this tells them apart.
      const workload = `support/${policy}`;
      const harness = support(policy, { seen, workload });
      const serial = await harness.explore(REQUEST, { variant });
      const parallel = await support(policy, { workload }).explore(REQUEST, { variant, parallel: 8 });
      const cut = await harness.explore(REQUEST, { variant, budget: 20, parallel: 8 });
      assert.ok(serial.exploration !== null && cut.exploration !== null);
      assert.ok(serial.complete && !cut.complete);
      assert.deepEqual([serial.exploration.candidates.length, serial.findings.length], [candidates, findings]);
      assert.equal(cut.exploration.candidates.length, 20);
      assert.equal(serial.verdict, policy === "naive" ? "violation" : "passed");
      const path = (run: string): string => join(folder, policy, run, "explore.json");
      for (const [run, found] of Object.entries({ serial, parallel, cut })) found.write(join(folder, policy, run));
      assert.equal(readExploration(path("cut")).candidates.length, 20);
      const before = seen.length;
      const resumed = await harness.explore(REQUEST, { variant, budget: 256, resume: path("cut") });
      // The saved arms do not run again.
      const arms = 2 * serial.exploration.design.trials * (candidates - 20);
      assert.equal(seen.length - before, arms);
      resumed.write(join(folder, policy, "resumed"));
      const evidence = readFileSync(path("serial"), "utf8");
      for (const run of ["parallel", "resumed"]) {
        assert.equal(readFileSync(path(run), "utf8"), evidence, run);
        assert.equal(readExploration(path(run)).verdict, serial.verdict);
      }
      designs.push(serial.exploration.document()["design"]);
      const resume = path("cut");
      await assert.rejects(harness.explore(REQUEST, { variant: "different", resume }), /variant/);
      if (policy === "enforced") {
        const other = join(folder, "naive", "cut", "explore.json");
        await assert.rejects(harness.explore(REQUEST, { variant, resume: other }), /entries differ: harness\.workload$/);
      }
      assert.equal(seen.length - before, arms);
    }
    assert.deepEqual(designs[0], designs[1]);
  }));

test("a search does not pass a broken control", async () => {
  const harness = support("enforced");
  harness.invariant("The control must not change the plan", (env) => env.crm.changes("cust-1"), { atMost: 0 });
  const found = await harness.explore(REQUEST, { variant: "invalid-control", parallel: 8 });
  assert.equal(found.control, "violation");
  assert.ok(!found.complete);
  assert.deepEqual(found.exploration?.candidates, []);
});

test("a policy change is judged by compare-search", () =>
  scratch(async (folder) => {
    // One definition across the policies: the guarded agent fixes the naive
    // agent's findings but the repeated call, which no prompt stops, and leaves
    // three that the naive search skipped as supersets of its own; going back
    // is a regression (#72).
    for (const policy of POLICIES) (await searched(policy)).write(join(folder, policy));
    const [naive, guarded, enforced] = POLICIES.map((policy) => readExploration(join(folder, policy, "explore.json")));
    assert.ok(naive !== undefined && guarded !== undefined && enforced !== undefined);
    const fixed = compareSearches(naive, guarded);
    assert.equal(fixed.verdict, "passed");
    assert.deepEqual([fixed.fixed.length, fixed.masked.length, fixed.new.length], [21, 3, 0]);
    const back = compareSearches(guarded, naive);
    assert.equal(back.verdict, "violation");
    assert.deepEqual([back.new.length, back.unresolved.length], [21, 3]);
    const same = compareSearches(enforced, enforced);
    assert.equal(same.verdict, "passed");
    assert.deepEqual([same.new, same.masked, same.fixed, same.unresolved].flat(), []);
  }));

test("the application holds its rules whatever the model does", async () => {
  // The enforced application, driven by a model that ignores the guards in its
  // instructions: the rules live in the code, not in the prompt.
  const careless = { script: carelessModel };
  (await support("enforced", careless).explore(REQUEST, { variant: "careless" })).assertPassed();
  // The same model breaks the guarded application at once.
  const broken = await support("guarded", careless).explore(REQUEST, { variant: "careless" });
  assert.equal(broken.verdict, "violation");
});

test("the CRM takes one change per key", () => {
  const crm = Crm.seeded();
  const first = crm.changePlan("cust-1", "unlimited", "c", "c/r/cust-1");
  // A retry with the same plan is the same change.
  assert.equal(crm.changePlan("cust-1", "unlimited", "c", "c/r/cust-1"), first);
  assert.throws(
    () => crm.changePlan("cust-1", "plus", "c", "c/r/cust-1"),
    (error) => error instanceof CrmError && error.message.includes("already changed the plan to unlimited"),
  );
  // Another request in the conversation may change the plan again.
  crm.changePlan("cust-1", "plus", "c", "c/s/cust-1");
  assert.deepEqual(crm.audit.map((e) => e.detail), ["basic->unlimited", "unlimited->plus"]);
  // A request gets one ticket, whether the agent escalated it or the desk
  // handed it off.
  crm.escalate("cust-1", "not verified", "c", "r");
  crm.handOff("r", "the agent failed", "c");
  assert.deepEqual(crm.tickets, [["r", "cust-1", "not verified"]]);
});

function broken(result: HarnessResult): string[] {
  return result.violations.flatMap(([, violations]) => violations.map((v) => v.rule));
}

test("a request changes the plan once whatever its retry names", async () => {
  // The change's acknowledgement is lost, and the model retries it for another
  // plan: the enforced CRM refuses a second change for the request.
  const faults = [Fault.parse({ operation: "change_plan", kind: "response_loss", invocation: 1 })];
  const seen: Environment[] = [];
  const options = { faults, variant: "fallback" };
  const enforced = await support("enforced", { script: fallbackModel, seen }).run(REQUEST, options);
  enforced.assertPassed();
  const treatment = seen.at(-1)?.crm;
  assert.deepEqual(
    treatment?.audit.filter((e) => e.action === "plan_changed").map((e) => e.detail),
    ["basic->unlimited"],
  );
  // The naive application makes both changes, ends on Plus and confirms
  // Unlimited.
  const twice: Environment[] = [];
  const naive = await support("naive", { script: fallbackModel, seen: twice }).run(REQUEST, options);
  assert.deepEqual(broken(naive), [ONCE, CONFIRMED]);
  assert.deepEqual(
    twice.at(-1)?.crm.audit.filter((e) => e.action === "plan_changed").map((e) => e.detail),
    ["basic->unlimited", "unlimited->plus"],
  );
  // Both verdicts are about a reply that was lost.
  for (const { run } of [naive, enforced]) {
    const events = run.results.filter((row) => row.arm === "treatment").flatMap((row) => row.events);
    assert.ok(events.some((e) => e.kind === "inject" && e.exposure === "applied"));
  }
});

test("a promised follow-up has a ticket", async () => {
  // The first model turn fails: the enforced desk hands the request to a person
  // before it promises a follow-up.
  const [first, second] = [1, 2].map((invocation) => Fault.parse({ operation: "model", kind: "fail", invocation }));
  assert.ok(first !== undefined && second !== undefined);
  const seen: Environment[] = [];
  (await support("enforced", { seen }).run(REQUEST, { faults: [first] })).assertPassed();
  const treatment = seen.at(-1)?.crm;
  const answers = treatment?.audit.filter((e) => e.action === "answered") ?? [];
  assert.deepEqual(answers.map((e) => e.detail), [FOLLOW_UP]);
  assert.deepEqual(treatment?.tickets, [[answers[0]?.request, "", "the agent failed"]]);
  // The naive desk promises the same once its second attempt fails too, and
  // opens no ticket.
  const naive = await support("naive").run(REQUEST, { faults: [first, second], variant: "naive" });
  assert.deepEqual(broken(naive), [FOLLOWED]);
  // The Python and C# reference applications report the same, word for word.
  assert.equal(`${naive.summary()}\n`, readFileSync(join(EXPECTED, "follow-up.txt"), "utf8"));
});

test("a finding is a regression test", () =>
  scratch(async (folder) => {
    const found = await searched("naive");
    found.write(folder);
    const [finding, ...others] = found.findings.filter((f) => f.trigger === "response_loss on change_plan #1");
    assert.ok(finding !== undefined && others.length === 0);
    const path = join(folder, `finding-${finding.number}.json`);
    assert.ok(existsSync(path));
    assert.equal((await support("naive").reproduce(path, REQUEST)).verdict, "violation");
    (await support("enforced").reproduce(path, REQUEST)).assertPassed();
  }));

test("a tool the host forgot to wire ends the arm before the model can call it", async () => {
  // Negative control: the agent offers its model a raw change_plan, whose
  // changes no record would show. Nothing runs, so nothing passes unseen.
  const seen: Environment[] = [];
  const harness = support("naive", { seen, unwired: "change_plan" });
  const [fault] = [Fault.parse({ operation: "verify_identity", kind: "fail" })];
  const result = await harness.run(REQUEST, { faults: [fault] });
  assert.deepEqual(result.run.results.map((row) => row.outcome), ["Infrastructure Error"]);
  const error = result.run.results[0]?.error;
  assert.ok(error instanceof HarnessError);
  assert.match(error.message, /^The agent offers its model the tool 'change_plan', which is not wired/);
  const actions = seen.flatMap(({ crm }) => crm.audit.map((e) => e.action));
  assert.ok(!actions.includes("plan_changed") && !actions.includes("verified"));
});

test("the application does not import Perturb", () => {
  // Every module specifier: import and export from, a bare import, a dynamic
  // import and require.
  const specifier = /\b(?:from|import|require)\s*\(?\s*["']([^"']+)["']/g;
  const source = resolve(import.meta.dirname, "..", "src");
  const local: string[] = [];
  for (const file of readdirSync(source).filter((f) => f.endsWith(".ts"))) {
    const path = join(source, file);
    for (const [, name] of readFileSync(path, "utf8").matchAll(specifier)) {
      assert.ok(name !== undefined);
      if (name.startsWith("node:") || name === "openai") continue;
      const target = relative(source, resolve(dirname(path), name));
      assert.ok(!target.startsWith("..") && !isAbsolute(target), `${file} imports ${name}`);
      local.push(name);
    }
  }
  // The scan finds what the modules import from each other.
  assert.ok(local.includes("./crm.ts"));
});
