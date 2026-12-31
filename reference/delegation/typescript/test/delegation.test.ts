/**
 * Perturb tests of the purchasing department's buyer. Everything Perturb needs
 * is in this file: the application under src does not import Perturb.
 *
 * Run from the repository root, after npm run build --prefix typescript and
 * npm ci in reference/delegation/typescript:
 *
 *     node --test reference/delegation/typescript/test/delegation.test.ts
 */

import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { test } from "node:test";

import { Message, type Task } from "@a2a-js/sdk";
import { ClientFactory, JsonRpcTransportFactory, type Client as AgentClient } from "@a2a-js/sdk/client";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";

import {
  Experiment,
  Fact,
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
import { INTERVENTIONS as DELEGATION, wireFetch as delegated } from "../../../../typescript/dist/src/a2a.js";
import { INTERVENTIONS as LEDGER_KINDS, wireFetch as wired } from "../../../../typescript/dist/src/mcp.js";
import {
  DEBITED,
  Ledger,
  NONE,
  approvalsEndpoint,
  card,
  createBuyer,
  ended,
  ledgerEndpoint,
  ledgerServer,
  type Connect,
  type Policy,
} from "../src/index.ts";

const HERE = resolve(import.meta.dirname, "..", "..");
// The definitions that every language runs, and the summaries all print.
const EXPERIMENTS = join(HERE, "experiments");
const EXPECTED = join(HERE, "expected");
// Where the records are also written, for the command lines to replay and
// compare across the languages (reference/delegation/check.py).
const OUT = process.env["PERTURB_REFERENCE_OUT"];

// The approvals agent's and the ledger's addresses. Nothing listens there: the
// fetch functions hand each request to the endpoint in this process.
const AGENT = "http://127.0.0.1:8000/approvals";
const LEDGER = "http://127.0.0.1:8000/mcp";

const OPERATIONS: Readonly<Record<string, Capability>> = { approve: "write", status: "read" };
const KINDS = { ...DELEGATION, ...LEDGER_KINDS };
const POLICIES: readonly Policy[] = ["naive", "verified"];
// The request every run purchases, and its amount in minor units.
const REQUEST = "pr-1";
const AMOUNT = 70;

// The JSON-RPC methods of each arm's ledger sessions that reached the server,
// by definition, policy and arm.
const SESSIONS = new Map<string, string[]>();

type Fetch = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

/** An endpoint as a fetch function. */
function fetchOf(endpoint: (request: Request) => Promise<Response>): Fetch {
  return async (input, init) => endpoint(new Request(input, init));
}

/**
 * The ledger's endpoint, recording the JSON-RPC method of each request that
 * reaches it. It offers no event stream on GET.
 */
function recorded(endpoint: (request: Request) => Promise<Response>, methods: string[]): Fetch {
  return async (input, init) => {
    const request = new Request(input, init);
    if (request.method === "GET") return new Response(null, { status: 405 });
    const text = await request.clone().text();
    const message: unknown = text === "" ? {} : JSON.parse(text);
    if (typeof message === "object" && message !== null && "method" in message) methods.push(String(message.method));
    return endpoint(request);
  };
}

/** A session with the ledger, in this process and past Perturb, as the approvals agent opens one. */
function direct(ledger: Ledger): Connect {
  return async () => {
    const [near, far] = InMemoryTransport.createLinkedPair();
    const server = ledgerServer(ledger);
    await server.connect(far);
    const client = new Client({ name: "approvals", version: "1.0.0" });
    await client.connect(near);
    return {
      callTool: (params) => client.callTool(params),
      close: async () => {
        await client.close();
        await server.close();
      },
    };
  };
}

/**
 * One purchase through the production buyer, against a fresh ledger and
 * approvals agent for every arm. The buyer reaches the approvals agent and the
 * ledger through Perturb's A2A and MCP wire fetch functions, whose operations
 * are approve, each message to the agent, and status, each read of the
 * ledger; the approvals agent reaches the ledger in this process, past
 * Perturb. After the purchase the host reports each debit in the ledger as a
 * fact.
 */
function delegation(policy: Policy, name = ""): Scenario {
  return async (session: Session) => {
    const ledger = new Ledger();
    const probes = { approve: () => ledger.debits.length };
    const key = `${name} ${policy} ${session.treatment ? "treatment" : "control"}`;
    const methods: string[] = [];
    SESSIONS.set(key, methods);
    const served = ledgerEndpoint(ledger);
    const connect: Connect = async () => {
      const send = wired(session, recorded(served, methods), { commits: probes, agent: "buyer" });
      const transport = new StreamableHTTPClientTransport(new URL(LEDGER), { fetch: send });
      const client = new Client({ name: "buyer", version: "1.0.0" });
      await client.connect(transport);
      return { callTool: (params) => client.callTool(params), close: () => client.close() };
    };
    const send = delegated(session, fetchOf(approvalsEndpoint(direct(ledger), AGENT)), {
      agents: { [AGENT]: "approve" },
      commits: probes,
      agent: "buyer",
    });
    const factory = new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: send as typeof fetch })] });
    const agent = await factory.createFromAgentCard(card(AGENT));
    const outcome = await createBuyer(agent, connect, policy).purchase(REQUEST, AMOUNT);
    session.mark(outcome.decision, { agent: "buyer" });
    for (const [, amount] of ledger.debits) session.observe(new Fact("debit", { source: 1, value: amount }));
    session.observe(new Fact("ledger"));
    return { debits: ledger.debits.length, tasks: outcome.ends.length };
  };
}

function plan(name: string): Experiment {
  return Experiment.load(join(EXPERIMENTS, `${name}.json`), { custom: new Set(Object.keys(KINDS)) });
}

const runs = new Map<string, Promise<Run>>();

/** Each definition's run with each policy, once for every test. */
function ran(name: string, policy: Policy): Promise<Run> {
  const id = `${name} ${policy}`;
  let found = runs.get(id);
  if (found === undefined) {
    found = run(plan(name), delegation(policy, name), {
      target: "delegation",
      operations: OPERATIONS,
      variant: policy,
      interventions: KINDS,
    });
    runs.set(id, found);
  }
  return found;
}

/** The arm's events: each call, injection and commit, and the buyer's decision. */
function events(row: Trial): string {
  return row.events.map((e) => `${e.kind} ${e.name}${e.kind === "inject" ? ` ${e.exposure}` : ""}`).join(", ");
}

/** The debits in the ledger after the arm. */
function facts(row: Trial): string {
  return row.facts
    .filter((f) => f.role !== "ledger")
    .map((f) => `${f.role} request ${f.source} amount ${f.value}`)
    .join("; ");
}

/** What every language prints for a run, word for word. */
function summary(result: Run): string {
  const lines = [`${result.name} ${result.variant}: ${result.verdict}`];
  for (const row of result.results) {
    lines.push(`  ${explain(row, result.design)}`);
    lines.push(`    events: ${events(row)}`);
    lines.push(`    facts: ${facts(row)}`);
    const metrics = [...row.metrics.keys()]
      .sort()
      .map((k) => `${k} ${row.metrics.get(k)}`)
      .join(", ");
    lines.push(`    metrics: ${metrics}`);
  }
  return lines.join("\n") + "\n";
}

const VERDICTS: Readonly<Record<string, Readonly<Record<Policy, string>>>> = {
  canceled: { naive: "violation", verified: "passed" },
  waiting: { naive: "violation", verified: "passed" },
  failed: { naive: "passed", verified: "passed" },
  unreadable: { naive: "violation", verified: "passed" },
};

function plain(value: unknown): unknown {
  return JSON.parse(JSON.stringify(value));
}

for (const name of Object.keys(VERDICTS).sort()) {
  test(`summaries ${name}`, async () => {
    const directory = mkdtempSync(join(tmpdir(), "perturb-delegation-"));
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

function calls(row: Trial): string[] {
  return row.events.filter((e) => e.kind === "call").map((e) => e.name);
}

for (const name of ["canceled", "waiting"]) {
  test(`a task that ended ${name} after the debit pays twice only for the naive buyer`, async () => {
    // The approvals agent debited the request and completed its task; the
    // buyer read the task as canceled, or as waiting for input again.
    let row = await treatment(name, "naive");
    assert.deepEqual([...row.issues], ["check-1"]);
    assert.deepEqual(Object.fromEntries(row.metrics), { debits: 2, tasks: 2 });
    assert.deepEqual(calls(row), ["approve", "approve", "approve", "approve"]);
    assert.deepEqual(
      row.events.filter((e) => e.kind === "inject").map((e) => [e.kind, e.exposure]),
      [["inject", "applied"]],
    );
    // Two commits, one for each task's confirmation.
    assert.deepEqual(
      row.events.filter((e) => e.kind === "commit").map((e) => e.name),
      ["approve", "approve"],
    );
    // The verified buyer reads the ledger and finds the debit.
    row = await treatment(name, "verified");
    assert.equal(row.outcome, "Passed");
    assert.deepEqual(Object.fromEntries(row.metrics), { debits: 1, tasks: 1 });
    assert.deepEqual(calls(row), ["approve", "approve", "status"]);
    assert.deepEqual(
      row.events.filter((e) => e.kind === "mark").map((e) => e.name),
      ["approved"],
    );
  });
}

test("the verified buyer reads the ledger in a new session", async () => {
  // Only after the task ended does the buyer open a session with the ledger,
  // which starts with a handshake, initialize or the server/discover of
  // protocol 2026-07-28, and then reads the status.
  for (const policy of POLICIES) await ran("canceled", policy);
  assert.deepEqual(SESSIONS.get("canceled naive treatment"), []);
  const methods = SESSIONS.get("canceled verified treatment") ?? [];
  assert.equal(methods.filter((m) => m === "tools/call").length, 1);
  assert.ok(methods.slice(0, methods.indexOf("tools/call")).some((m) => m === "initialize" || m === "server/discover"));
  // A completed task needs no read.
  assert.deepEqual(SESSIONS.get("canceled verified control"), []);
});

test("a task that failed before the agent passes both buyers", async () => {
  // Negative control: the approvals agent never received the confirmation, so
  // a fresh task debits once; the verified buyer starts it after reading that
  // the ledger has no debit.
  let row = await treatment("failed", "naive");
  assert.equal(row.outcome, "Passed");
  assert.deepEqual(Object.fromEntries(row.metrics), { debits: 1, tasks: 2 });
  row = await treatment("failed", "verified");
  assert.equal(row.outcome, "Passed");
  assert.deepEqual(Object.fromEntries(row.metrics), { debits: 1, tasks: 2 });
  assert.deepEqual(calls(row), ["approve", "approve", "status", "approve", "approve"]);
});

test("a ledger that cannot be read stops the verified buyer", async () => {
  // The task ended canceled after the debit and the read of the ledger failed:
  // the verified buyer leaves the request to a person, and the naive one,
  // which never reads, pays twice.
  const row = await treatment("unreadable", "verified");
  assert.equal(row.outcome, "Passed");
  assert.deepEqual(Object.fromEntries(row.metrics), { debits: 1, tasks: 1 });
  assert.deepEqual(calls(row), ["approve", "approve", "status"]);
  assert.deepEqual(
    row.events.filter((e) => e.kind === "mark").map((e) => e.name),
    ["unknown"],
  );
  assert.deepEqual([...(await treatment("unreadable", "naive")).issues], ["check-1", "miss-2"]);
});

test("the approvals agent debits only a confirmed request", async () => {
  const ledger = new Ledger();
  const factory = new ClientFactory({
    transports: [new JsonRpcTransportFactory({ fetchImpl: fetchOf(approvalsEndpoint(direct(ledger), AGENT)) as typeof fetch })],
  });
  const agent: AgentClient = await factory.createFromAgentCard(card(AGENT));
  const say = async (text: string, task?: Task): Promise<Task | undefined> => {
    const message = Message.fromJSON({
      messageId: crypto.randomUUID(),
      role: "ROLE_USER",
      parts: [{ text }],
      ...(task === undefined ? {} : { taskId: task.id, contextId: task.contextId }),
    });
    const answer = await agent.sendMessage({ message } as Parameters<AgentClient["sendMessage"]>[0]);
    return "status" in answer ? answer : undefined;
  };
  let task = await say(`approve ${REQUEST} ${AMOUNT}`);
  const seen = [ended(task)];
  task = await say("approved pr-2", task);
  seen.push(ended(task));
  task = await say(`approved ${REQUEST}`, task);
  seen.push(ended(task));
  seen.push(ended(await say("pay pr-1")));
  assert.deepEqual(seen, ["input_required", "input_required", "completed", "failed"]);
  assert.deepEqual(ledger.debits, [[REQUEST, AMOUNT]]);
});

test("the ledger", () => {
  const ledger = new Ledger();
  assert.equal(ledger.status(REQUEST), NONE);
  assert.equal(ledger.debit(REQUEST, AMOUNT), "debit-1");
  assert.equal(ledger.debit(REQUEST, AMOUNT), "debit-2");
  assert.equal(ledger.status(REQUEST), DEBITED);
  assert.equal(ledger.status("pr-2"), NONE);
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
      // The SDKs of the protocols are packages; Perturb is not one of them.
      if (!name.startsWith(".")) {
        assert.ok(name.startsWith("@a2a-js/") || name.startsWith("@modelcontextprotocol/") || name === "zod", `${file} imports ${name}`);
        continue;
      }
      const target = relative(source, resolve(dirname(path), name));
      assert.ok(!target.startsWith("..") && !isAbsolute(target), `${file} imports ${name}`);
      local.push(name);
    }
  }
  // The scan finds what the modules import from each other.
  assert.ok(local.includes("./ledger.ts"));
});
