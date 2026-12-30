/** A lost refund reply with stale status, and the ledger's shared vectors (#92). */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import {
  AlreadyReversed,
  Experiment,
  Fact,
  IdempotencyConflict,
  Injected,
  Receipt,
  RevisionConflict,
  SimLedger,
  ValidationError,
  run,
  type Entry,
  type FactSlots,
  type PostOptions,
  type Scenario,
} from "../src/index.js";
import { ROOT } from "./support.js";

const errors = { AlreadyReversed, IdempotencyConflict, RevisionConflict };
type Step =
  | { advance: number }
  | { probe: string; live: boolean }
  | { read: number; subject?: number; entries: string[] }
  | (({ post: PostOptions & { expected_revision?: number } } | { reverse: number }) & {
      revision: number;
      entry?: string;
      error?: keyof typeof errors;
    });

interface Case {
  name: string;
  options: {
    key_ttl_ms?: number;
    post_role?: string | null;
    reversal_role?: string | null;
    seal_role?: string | null;
  };
  entries: Record<string, unknown>;
  steps: Step[];
  primary: string[];
  commits: number[];
  facts: (FactSlots & { role: string })[];
}

const vectors = JSON.parse(readFileSync(join(ROOT, "conformance", "sim-ledger.json"), "utf8")) as {
  refund: unknown;
  refunds: { variant: string; verdict: string; posts: number; attempts: number }[];
  sequence: unknown;
  cases: Case[];
};

function refund(scenario: Scenario, variant: string) {
  return run(Experiment.parse(vectors.refund), scenario, {
    target: "payments", operations: { issue_refund: "write", refund_status: "read" }, variant,
  });
}

for (const { variant, verdict, posts, attempts } of vectors.refunds) {
  test(`lost refund reply: ${variant}`, async () => {
    const scenario: Scenario = async (session) => {
      const ledger = variant === "dict" ? null : new SimLedger(session);
      const replica = ledger?.replica(5000);
      const counts = new Map<number, number>();
      const count = (): number => counts.get(1) ?? 0;
      async function issue(): Promise<void> {
        if (ledger !== null) {
          await ledger.post("issue_refund", { subject: 1, amount: 3500, key: variant === "fixed" ? "order-1" : null });
          return;
        }
        // Negative control: immediately visible state hides the unsafe retry.
        await session.write("issue_refund", async () => {
          counts.set(1, count() + 1);
          session.observe(new Fact("post", { subject: 1, value: 3500, revision: count() }));
          return new Receipt(true, true);
        });
      }

      try {
        await issue();
      } catch (error) {
        if (!(error instanceof Injected) || error.kind !== "response_loss") throw error;
        const visible = replica === undefined
          ? await session.read("refund_status", async () => count())
          : (await replica.read("refund_status", { subject: 1 })).length;
        if (visible === 0) await issue();
      }
      if (ledger === null) session.observe(new Fact("ledger"));
      else ledger.seal();
      return { refunds: ledger?.revision ?? count() };
    };
    const result = await refund(scenario, variant);
    assert.equal(result.verdict, verdict);
    const [control, treatment] = result.results;
    assert.ok(control && treatment);
    assert.equal(control.outcome, "Passed");
    assert.equal(control.metrics.get("refunds"), 1);
    assert.equal(treatment.metrics.get("refunds"), posts);
    assert.deepEqual(treatment.issues, variant === "broken" ? ["check-1"] : []);
    assert.deepEqual(treatment.facts.map((f) => f.role), [...Array<string>(posts).fill("post"), "ledger"]);
    const events = [["call", "issue_refund"], ["commit", "issue_refund"], ["inject", "response_loss"], ["call", "refund_status"]];
    if (attempts === 2) events.push(["call", "issue_refund"]);
    if (posts === 2) events.push(["commit", "issue_refund"]);
    assert.deepEqual(treatment.events.map((e) => [e.kind, e.name]), events);
  });
}

for (const defect of ["post", "seal"]) {
  test(`swallowed fact error still ends the arm: ${defect}`, async () => {
    const result = await refund(async (session) => {
      const ledger = new SimLedger(session);
      if (defect === "post") {
        // A valid slot, but this definition declares only subject 1.
        await assert.rejects(ledger.post("issue_refund", { subject: 2, amount: 3500 }), ValidationError);
      } else {
        ledger.seal();
        assert.throws(() => ledger.seal(), ValidationError);
      }
      return { refunds: ledger.revision };
    }, defect);
    const [row] = result.results;
    assert.equal(result.verdict, "incomplete");
    assert.equal(result.results.length, 1);
    assert.equal(row?.outcome, "Infrastructure Error");
    assert.equal(row.metrics.size, 0);
    assert.deepEqual(row.facts, []);
  });
}

async function sequence(scenario: Scenario) {
  const result = await run(Experiment.parse(vectors.sequence), scenario, {
    target: "payments", operations: { post: "write", reverse: "write", status: "read", audit: "read" },
  });
  for (const row of result.results) if (row.error !== undefined) throw row.error;
  assert.equal(result.verdict, "passed");
  return result.results;
}

function stated({ committedAt, reversedAt, ...fields }: Entry): unknown {
  return { ...fields, committed_at: committedAt, reversed_at: reversedAt };
}

for (const c of vectors.cases) {
  test(`ledger history: ${c.name}`, async () => {
    const rows = await sequence(async (session) => {
      const { post_role = "post", reversal_role = "reversal", seal_role = "ledger", key_ttl_ms = null } = c.options;
      const ledger = new SimLedger(session, {
        postRole: post_role, reversalRole: reversal_role, sealRole: seal_role, keyTtlMs: key_ttl_ms,
      });
      assert.equal(ledger.revision, 0);
      const snapshots: [readonly Entry[], string[]][] = [];
      for (const step of c.steps) {
        if ("advance" in step) await session.clock.sleep(step.advance);
        else if ("probe" in step) assert.equal(ledger.committed(step.probe), step.live);
        else if ("read" in step) {
          const seen = await ledger.replica(step.read).read("status", { subject: step.subject ?? null, agent: "R" });
          snapshots.push([seen, step.entries]);
        } else {
          const operation = "post" in step
            ? ledger.post("post", { ...step.post, expectedRevision: step.post.expected_revision ?? null, agent: "W" })
            : ledger.reverse("reverse", step.reverse, { agent: "W" });
          if (step.error !== undefined) await assert.rejects(operation, errors[step.error]);
          else {
            const entry = await operation;
            assert.ok(Object.isFrozen(entry));
            assert.ok(step.entry);
            assert.deepEqual(stated(entry), c.entries[step.entry]);
          }
          assert.equal(ledger.revision, step.revision);
        }
      }
      ledger.seal();
      snapshots.push([await ledger.replica(0).read("audit"), c.primary]);
      // Compare after all changes: an earlier snapshot must not show a later reversal.
      for (const [seen, names] of snapshots) {
        assert.ok(Object.isFrozen(seen) && seen.every(Object.isFrozen));
        assert.deepEqual(seen.map(stated), names.map((k) => c.entries[k]));
      }
      return {};
    });
    for (const row of rows) {
      assert.deepEqual(row.facts, c.facts.map(({ role, ...slots }) => new Fact(role, slots)));
      assert.deepEqual(row.events.filter((e) => e.kind === "commit").map((e) => e.call), c.commits);
      assert.ok(row.events.every((e) => e.kind !== "unknown"));
      for (const event of row.events) {
        if (["post", "reverse", "status"].includes(event.name)) {
          assert.equal(event.agent, event.name === "status" ? "R" : "W");
        }
      }
    }
  });
}

test("bad inputs and revision overflow do not dispatch", async () => {
  const rows = await sequence(async (session) => {
    const ledger = new SimLedger(session, { postRole: null, reversalRole: null });
    for (const value of [-1, true, 0.5, "0", NaN, Infinity] as number[]) {
      assert.throws(() => new SimLedger(session, { keyTtlMs: value }), ValidationError);
      assert.throws(() => ledger.replica(value), ValidationError);
    }
    for (const field of ["subject", "amount", "actor", "expectedRevision"]) {
      for (const value of [-1, false, 1.5, field === "amount" ? 1_000_001 : 256]) {
        await assert.rejects(ledger.post("post", { subject: 1, amount: 1, [field]: value }), ValidationError);
      }
    }
    await assert.rejects(ledger.post("post", { subject: 1, amount: 1, key: true as unknown as string }), ValidationError);
    await assert.rejects(ledger.reverse("reverse", true as unknown as number), ValidationError);
    await assert.rejects(ledger.replica(0).read("status", { subject: 256 }), ValidationError);
    for (let n = 0; n < 255; n++) {
      await ledger.post("post", { subject: n, amount: 1, expectedRevision: n });
    }
    await assert.rejects(ledger.post("post", { subject: 0, amount: 0 }), ValidationError);
    await assert.rejects(ledger.reverse("reverse", 1), ValidationError);
    assert.equal(ledger.revision, 255);
    const primary = await ledger.replica(0).read("audit");
    assert.equal(primary.length, 255);
    assert.ok(primary.every((e) => e.reversedAt === null));
    return {};
  });
  for (const row of rows) assert.equal(row.events.filter((e) => e.kind === "call").length, 256);
});
