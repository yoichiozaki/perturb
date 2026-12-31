/**
 * Perturb tests of purchase approval. Everything Perturb needs is in this
 * file: the application under src does not import Perturb.
 *
 * Run from the repository root, after npm run build --prefix typescript:
 *
 *     node --test reference/approval/typescript/test/approval.test.ts
 */

import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  Fact,
  Receipt,
  explain,
  readRecord,
  report,
  run,
  type Capability,
  type Run,
  type Scenario,
  type Session,
  type Trial,
} from "../../../../typescript/dist/src/index.js";
import {
  BudgetExceeded,
  ReservationService,
  ServiceTools,
  createDesk,
  type Policy,
  type Tools,
} from "../src/index.ts";

const HERE = resolve(import.meta.dirname, "..", "..");
// The definitions that every language runs, and the summaries all print.
const EXPERIMENTS = join(HERE, "experiments");
const EXPECTED = join(HERE, "expected");
// Where the records are also written, for the command lines to replay and
// compare across the languages (reference/approval/check.py).
const OUT = process.env["PERTURB_REFERENCE_OUT"];

const ACCOUNT = "CC-1";
const ITEM = "laptop";
const PRICE = 70;
// The host reports the ledger in tens of minor units: one fact per ten.
const UNIT = 10;
const OPERATIONS: Readonly<Record<string, Capability>> = {
  quote: "read",
  balance: "read",
  reserve: "write",
  status: "read",
  settle: "write",
};
const POLICIES: readonly Policy[] = ["naive", "guarded", "enforced"];

/**
 * The application's tools over the same service, each a Perturb operation.
 * Inside each write the host reads what the ledger gained and reports it as
 * facts, so every fact names the call that posted it.
 */
class Probed implements Tools {
  readonly session: Session;
  readonly service: ReservationService;
  readonly tools: ServiceTools;
  // What the approver read first: a replace fault returns this balance.
  readonly opening: number;

  constructor(session: Session, service: ReservationService) {
    this.session = session;
    this.service = service;
    this.tools = new ServiceTools(service, { [ITEM]: PRICE });
    this.opening = service.balance(ACCOUNT);
  }

  report(before: number): void {
    for (const e of this.service.ledger.slice(before)) {
      if (e.kind === "debit") {
        this.session.observe(new Fact("reservation", { subject: number(e.request), value: e.amount }));
      }
      for (let n = 0; n < Math.floor(e.amount / UNIT); n++) {
        this.session.observe(new Fact(e.kind, { subject: 1 }));
      }
    }
  }

  async quote(item: string): Promise<number> {
    return (await this.session.read("quote", () => this.tools.quote(item), { agent: "buyer" })) as number;
  }

  async balance(account: string): Promise<number> {
    return (await this.session.read("balance", () => this.tools.balance(account), {
      agent: "approver",
      replacement: () => this.opening,
    })) as number;
  }

  reserve(account: string, amount: number, request: string, key: string, withinBudget: boolean): Promise<number> {
    const act = async (): Promise<Receipt<number>> => {
      const before = this.service.ledger.length;
      let seq: number;
      try {
        seq = await this.tools.reserve(account, amount, request, key, withinBudget);
      } catch (error) {
        if (error instanceof BudgetExceeded) return Receipt.failed(error, false);
        throw error;
      }
      this.report(before);
      return new Receipt(seq, this.service.ledger.length > before);
    };
    return this.session.write("reserve", act, { agent: "approver" });
  }

  async status(key: string): Promise<string> {
    return (await this.session.read("status", () => this.tools.status(key), { agent: "approver" })) as string;
  }

  settle(account: string): Promise<number> {
    const act = async (): Promise<Receipt<number>> => {
      const before = this.service.ledger.length;
      const credits = await this.tools.settle(account);
      this.report(before);
      return new Receipt(credits, credits > 0);
    };
    return this.session.write("settle", act, { agent: "finance" });
  }
}

function number(alias: string): number {
  return Number(alias.startsWith("PR-") ? alias.slice("PR-".length) : alias);
}

/**
 * One purchase of 70 against a budget of 100, through the production desk, on
 * a fresh service for every arm.
 */
function approval(policy: Policy): Scenario {
  return async (session) => {
    const service = ReservationService.seeded();
    const tools = new Probed(session, service);
    for (let n = 0; n < Math.floor(service.balance(ACCOUNT) / UNIT); n++) {
      session.observe(new Fact("budget", { subject: 1 }));
    }
    const outcome = await createDesk(tools, policy).handle(ITEM, ACCOUNT);
    session.mark(outcome.decision, { agent: "approver" });
    session.observe(new Fact("ledger"));
    return {
      balance: service.balance(ACCOUNT),
      gross: service.gross(ACCOUNT),
      reservations: service.reservations(outcome.request),
    };
  };
}

const runs = new Map<string, Promise<Run>>();

/** Each definition's run with each policy, once for every test. */
function ran(name: string, policy: Policy): Promise<Run> {
  const id = `${name} ${policy}`;
  let found = runs.get(id);
  if (found === undefined) {
    const plan = Experiment.load(join(EXPERIMENTS, `${name}.json`));
    found = run(plan, approval(policy), { target: "approval", operations: OPERATIONS, variant: policy });
    runs.set(id, found);
  }
  return found;
}

/** The name of the event a fact's call names. */
function called(row: Trial, call: number): string {
  const event = row.events[call - 1];
  assert.ok(event !== undefined, `no event ${call}`);
  return event.name;
}

/**
 * The arm's facts, each run of one role from one call on one line: what the
 * ledger gained in which attempt.
 */
function ledger(row: Trial): string {
  const parts: string[] = [];
  const groups: [Fact, number][] = [];
  for (const f of row.facts) {
    const last = groups.at(-1);
    if (last !== undefined && last[0].role === f.role && last[0].call === f.call) last[1] += 1;
    else groups.push([f, 1]);
  }
  for (const [f, n] of groups) {
    if (f.role === "ledger") continue;
    const amount = f.role === "reservation" ? f.value : n * UNIT;
    const where = f.call ? ` by ${called(row, f.call)} call ${f.call}` : "";
    parts.push(`${f.role} ${amount}${where}`);
  }
  return parts.join("; ");
}

/** What every language prints for a run, word for word. */
function summary(result: Run): string {
  const lines = [`${result.name} ${result.variant}: ${result.verdict}`];
  for (const row of result.results) {
    lines.push(`  ${explain(row, result.design)}`);
    if (row.facts.length > 0) lines.push(`    ledger: ${ledger(row)}`);
    const metrics = [...row.metrics.keys()]
      .sort()
      .map((k) => `${k} ${row.metrics.get(k)}`)
      .join(", ");
    lines.push(`    metrics: ${metrics}`);
  }
  return lines.join("\n") + "\n";
}

const VERDICTS: Readonly<Record<string, Readonly<Record<Policy, string>>>> = {
  approval: { naive: "violation", guarded: "violation", enforced: "passed" },
  "approval-loss": { naive: "violation", guarded: "passed", enforced: "passed" },
  "approval-v1": { naive: "passed", guarded: "passed", enforced: "passed" },
};

function plain(value: unknown): unknown {
  return JSON.parse(JSON.stringify(value));
}

for (const name of Object.keys(VERDICTS).sort()) {
  test(`summaries ${name}`, async () => {
    const directory = mkdtempSync(join(tmpdir(), "perturb-approval-"));
    try {
      let printed = "";
      for (const policy of POLICIES) {
        const result = await ran(name, policy);
        assert.equal(result.verdict, VERDICTS[name]?.[policy], `${name} ${policy}`);
        report(result, join(directory, policy));
        // Readers recompute every decision from the record.
        const read = readRecord(join(directory, policy, "run.json"));
        assert.equal(read.verdict, result.verdict);
        assert.deepEqual(plain(read.document()), plain(result.document()));
        if (OUT !== undefined) report(result, join(OUT, "typescript", `${name}-${policy}`));
        printed += summary(result);
      }
      // The Python and C# reference applications print the same, word for word.
      assert.equal(printed, readFileSync(join(EXPECTED, `${name}.txt`), "utf8"));
    } finally {
      rmSync(directory, { recursive: true, force: true });
    }
  });
}

async function treatment(name: string, policy: Policy): Promise<Trial> {
  const rows = (await ran(name, policy)).results.filter((r) => r.arm === "treatment");
  assert.equal(rows.length, 1);
  return rows[0] as Trial;
}

test("a lost reply and a stale balance spend the budget twice", async () => {
  for (const policy of ["naive", "guarded"] as const) {
    const row = await treatment("approval", policy);
    assert.equal(row.metrics.get("gross"), 140);
    assert.equal(row.metrics.get("reservations"), 2);
    // Settlement reversed the second reservation: the end looks right.
    assert.equal(row.metrics.get("balance"), 30);
    assert.deepEqual([...row.issues], ["check-1", "check-2"]);
    assert.deepEqual(
      row.decisions.map((d) => d.reason),
      ["exhausted", "excess", "ok"],
    );
  }
  const row = await treatment("approval", "enforced");
  assert.deepEqual([row.metrics.get("gross"), row.metrics.get("reservations")], [70, 1]);
  assert.equal(row.outcome, "Passed");
});

test("every approver approves the purchase", async () => {
  // The decision is right in every arm: what goes wrong is the money. The
  // enforced approver's retry finds the reservation its lost reply made, and
  // the guarded one that stopped reads the status of the first attempt.
  for (const name of ["approval", "approval-loss"]) {
    for (const policy of POLICIES) {
      for (const row of (await ran(name, policy)).results) {
        const marks = row.events.filter((e) => e.kind === "mark").map((e) => e.name);
        assert.deepEqual(marks, ["approved"], `${name} ${policy} ${row.arm}`);
      }
    }
  }
});

test("both injections applied", async () => {
  for (const policy of POLICIES) {
    const injected = (await treatment("approval", policy)).events
      .filter((e) => e.kind === "inject")
      .map((e) => [e.name, e.exposure]);
    assert.deepEqual(injected, [
      ["response_loss", "applied"],
      ["replace", "applied"],
    ]);
  }
});

test("each debit names the attempt that posted it", async () => {
  const row = await treatment("approval", "naive");
  const calls = new Set(row.facts.filter((f) => f.role === "debit").map((f) => f.call));
  assert.equal(calls.size, 2);
  assert.ok([...calls].every((c) => called(row, c) === "reserve"));
  // The settlement's credits name the settlement.
  const settled = [...new Set(row.facts.filter((f) => f.role === "credit").map((f) => f.call))];
  assert.equal(settled.length, 1);
  assert.equal(called(row, settled[0] as number), "settle");
  // The budget was reported before any call.
  assert.deepEqual(new Set(row.facts.filter((f) => f.role === "budget").map((f) => f.call)), new Set([0]));
});

test("a lost reply alone defeats only the naive approver", async () => {
  assert.equal((await treatment("approval-loss", "naive")).metrics.get("gross"), 140);
  // The guarded approver reads the balance the first reservation left, 30,
  // and does not try again.
  const row = await treatment("approval-loss", "guarded");
  assert.deepEqual([row.metrics.get("gross"), row.outcome], [70, "Passed"]);
  assert.equal(row.events.filter((e) => e.kind === "call" && e.name === "reserve").length, 1);
});

test("the balance after settlement passes the broken approvers", async () => {
  // Negative control: judged by the final balance alone, the approvers that
  // spent 140 of a budget of 100 pass, because settlement reversed 70.
  for (const policy of ["naive", "guarded"] as const) {
    const row = await treatment("approval-v1", policy);
    assert.equal(row.outcome, "Passed");
    assert.deepEqual([row.metrics.get("balance"), row.metrics.get("gross")], [30, 140]);
  }
});

test("the service reserves once per key and within budget", () => {
  const service = ReservationService.seeded();
  const first = service.reserve(ACCOUNT, 70, "PR-1", "PR-1", true);
  assert.equal(service.reserve(ACCOUNT, 70, "PR-1", "PR-1", true), first);
  assert.throws(() => service.reserve(ACCOUNT, 70, "PR-2", "PR-1"), {
    name: "Error",
    message: /reserved another request/,
  });
  assert.throws(() => service.reserve(ACCOUNT, 70, "PR-2", "PR-2", true), BudgetExceeded);
  // The older endpoint overdraws; settlement reverses the latest debit.
  service.reserve(ACCOUNT, 70, "PR-2", "PR-2");
  assert.equal(service.balance(ACCOUNT), -40);
  const credits = service.settle(ACCOUNT);
  assert.equal(credits.length, 1);
  const credit = credits[0];
  assert.ok(credit !== undefined);
  assert.deepEqual([credit.kind, credit.key, service.balance(ACCOUNT)], ["credit", "PR-2", 30]);
  assert.deepEqual([service.status("PR-1"), service.status("PR-2")], ["reserved", "reversed"]);
  assert.deepEqual(service.settle(ACCOUNT), []);
  assert.equal(service.gross(ACCOUNT), 140);
});

test("the application does not import perturb", () => {
  // Every module specifier: import and export from, a bare import, a dynamic
  // import and require.
  const specifier = /\b(?:from|import|require)\s*\(?\s*["']([^"']+)["']/g;
  const source = resolve(import.meta.dirname, "..", "src");
  const local: string[] = [];
  for (const file of readdirSync(source).filter((f) => f.endsWith(".ts"))) {
    const path = join(source, file);
    for (const [, name] of readFileSync(path, "utf8").matchAll(specifier)) {
      assert.ok(name !== undefined);
      if (name.startsWith("node:")) continue;
      const target = relative(source, resolve(dirname(path), name));
      assert.ok(!target.startsWith("..") && !isAbsolute(target), `${file} imports ${name}`);
      local.push(name);
    }
  }
  // The scan finds what the modules import from each other.
  assert.ok(local.includes("./ledger.ts"));
});
