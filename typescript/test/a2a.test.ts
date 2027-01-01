// The A2A adapter against the shared wire vectors and the A2A JavaScript SDK,
// as integrations/agents/test_adapters.py tests the Python WireTransport and
// AdapterTests.cs the .NET A2AWireHandler.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { AgentCard, GetTaskRequest, Message, formatSSEEvent, taskStateToJSON, TaskState } from "@a2a-js/sdk";
import { ClientFactory, JsonRpcTransportFactory, type Client } from "@a2a-js/sdk/client";
import {
  AgentEvent,
  DefaultRequestHandler,
  InMemoryTaskStore,
  JsonRpcTransportHandler,
  ServerCallContext,
  type AgentExecutor,
  type ExecutionEventBus,
  type RequestContext,
} from "@a2a-js/sdk/server";

import {
  Experiment,
  ExperimentStopped,
  Unchanged,
  ValidationError,
  explore,
  phaseOf,
  run,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import { INTERVENTIONS, wireFetch, type Fetch, type Fixture } from "../src/a2a.js";
import type { JsonObject } from "../src/model.js";
import { ROOT, disconnected, rejection, received, receivedFields } from "./support.js";

type Row = Run["results"][number];

const CUSTOM = new Set(Object.keys(INTERVENTIONS));
const SOURCE = JSON as unknown as { rawJSON(text: string): unknown; isRawJSON(value: unknown): boolean };

const FILE = readFileSync(join(ROOT, "conformance", "a2a-wire.json"), "utf8");
const A2A = JSON.parse(FILE) as JsonObject;
// The requests again, each number as the file writes it, so that 1.0 is sent
// as Python's json.dumps sends it rather than as 1.
const WRITTEN = JSON.parse(FILE, (_key: string, value: unknown, context?: { source?: string }) =>
  typeof value === "number" && context?.source !== undefined ? SOURCE.rawJSON(context.source) : value,
) as JsonObject;
const CASES = A2A["cases"] as JsonObject[];
const OPERATIONS = A2A["operations"] as Record<string, "read" | "write" | "call">;

function plan(faults: readonly object[], version = "perturb.dev/v1"): Experiment {
  return Experiment.parse(
    {
      apiVersion: version,
      name: "adapters",
      target: "adapters",
      hypothesis: "Adapters surface faults natively.",
      trials: 1,
      seed: 0,
      faults,
      checks: [{ kind: "min", metric: "done", limit: 1 }],
    },
    { custom: CUSTOM },
  );
}

function execute(experiment: Experiment, scenario: Scenario, registered: Record<string, string> = OPERATIONS): Promise<Run> {
  return run(experiment, scenario, {
    target: "adapters",
    operations: registered as Record<string, "read" | "write" | "call">,
    interventions: INTERVENTIONS,
  });
}

function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value) && !SOURCE.isRawJSON(value);
}

/** A text that the conformance file states in pieces: a string as it is, and a string with a count repeated. */
function text(pieces: readonly unknown[]): string {
  return pieces.map((p) => (typeof p === "string" ? p : (p as [string, number])[0].repeat((p as [string, number])[1]))).join("");
}

/** One byte per character, as the vectors state a body. */
function latin1(value: string): Uint8Array {
  return Uint8Array.from(value, (c) => c.charCodeAt(0));
}

/** How deeply the arrays and objects of a JSON text nest. */
function nesting(value: string): number {
  let [depth, most, quoted] = [0, 0, false];
  for (let i = 0; i < value.length; i += 1) {
    const c = value[i];
    if (quoted) {
      if (c === "\\") i += 1;
      else if (c === '"') quoted = false;
    } else if (c === '"') quoted = true;
    else if (c === "[" || c === "{") most = Math.max(most, (depth += 1));
    else if (c === "]" || c === "}") depth -= 1;
  }
  return most;
}

/**
 * A body as Python's json.loads reads bytes, or null where it raises: UTF-8,
 * after a byte order mark or without one, no deeper than CPython's default
 * recursion limit lets its parser go. UTF-16 and UTF-32, which no case sends,
 * are left out.
 */
function loads(bytes: Uint8Array): unknown {
  try {
    const decoded = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    return nesting(decoded) > 1000 ? null : (JSON.parse(decoded) as unknown);
  } catch {
    return null;
  }
}

async function bytesOf(init: RequestInit | undefined): Promise<Uint8Array> {
  const body = init?.body;
  return body === undefined || body === null ? new Uint8Array() : new Uint8Array(await new Response(body).arrayBuffer());
}

/** The path of an absolute URL as written, without its query and fragment. */
function pathOf(url: string): string {
  return url.replace(/^[a-z][a-z0-9+.-]*:\/\/[^/?#]*/i, "").split(/[?#]/)[0] as string;
}

/**
 * The conformance file's agents: a served task, a stream of the streamed
 * results, or an empty result, with each message to the refunds agent counted.
 * With remote "error", every message gets the file's JSON-RPC failure, and with
 * an answer, every message gets that text, as an event stream for a streaming
 * message. With drop, the connection fails before or after the server handles
 * the message, as fetch fails. heard collects each message with the names of
 * the fields it came with, and a request whose signal aborted fails as fetch
 * fails it.
 */
function server(
  ledger: string[],
  sent: unknown[],
  remote: unknown = null,
  answer: string | null = null,
  drop: string | null = null,
  heard: Array<[unknown, Set<string>]> = [],
): Fetch {
  return async (input, init) => {
    if (init?.signal?.aborted === true) throw new DOMException("This operation was aborted", "AbortError");
    if (drop === "before") throw new TypeError("fetch failed");
    // A body that .NET would not parse, such as one with NaN, has no method.
    const message = loads(await bytesOf(init));
    sent.push(message);
    heard.push([message, received(input, init)]);
    const fields = isObject(message) ? message : {};
    const method = fields["method"];
    const sends = method === "SendMessage" || method === "SendStreamingMessage";
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (sends && pathOf(url).replace(/\/+$/, "") === "/refunds") ledger.push("refunded");
    if (drop !== null) throw new TypeError("fetch failed");
    const id = Object.hasOwn(fields, "id") ? fields["id"] : null;
    if (sends && answer !== null) {
      const media = method === "SendStreamingMessage" ? "text/event-stream" : "application/json";
      return new Response(answer, { status: 200, headers: { "content-type": media } });
    }
    if (sends && remote === "error") return Response.json({ jsonrpc: "2.0", id, error: A2A["failure"] });
    if (method === "SendStreamingMessage") {
      const events = (A2A["streamed"] as unknown[])
        .map((result) => `data: ${JSON.stringify({ jsonrpc: "2.0", id, result })}\n\n`)
        .join("");
      return new Response(events, { status: 200, headers: { "content-type": "text/event-stream" } });
    }
    return Response.json({ jsonrpc: "2.0", id, result: method === "SendMessage" ? A2A["served"] : {} });
  };
}

/**
 * Whether actual is expected, where a string in angle brackets is a made-up
 * id: a non-empty string, the same wherever the same name appears.
 */
function bound(expected: unknown, actual: unknown, names: Map<string, unknown>): boolean {
  if (typeof expected === "string" && expected.startsWith("<") && expected.endsWith(">")) {
    if (typeof actual !== "string" || actual === "") return false;
    if (!names.has(expected)) names.set(expected, actual);
    return names.get(expected) === actual;
  }
  if (Array.isArray(expected)) {
    return (
      Array.isArray(actual) && expected.length === actual.length && expected.every((e, i) => bound(e, actual[i], names))
    );
  }
  if (isObject(expected)) {
    if (!isObject(actual)) return false;
    const keys = Object.keys(expected);
    return (
      keys.length === Object.keys(actual).length &&
      keys.every((key) => Object.hasOwn(actual, key) && bound(expected[key], actual[key], names))
    );
  }
  return expected === actual;
}

/** The value with each string in angle brackets replaced by the id bound to that name. */
function named(value: unknown, names: ReadonlyMap<string, unknown>): unknown {
  if (typeof value === "string" && names.has(value)) return names.get(value);
  if (Array.isArray(value)) return value.map((item) => named(item, names));
  if (isObject(value)) return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, named(item, names)]));
  return value;
}

function streamResults(body: string, id: unknown): unknown[] {
  const results: unknown[] = [];
  for (const event of body.split("\n\n")) {
    for (const line of event.split(/\r\n|\r|\n/)) {
      if (!line.startsWith("data:")) continue;
      const reply = JSON.parse(line.slice(5)) as JsonObject;
      assert.deepStrictEqual(reply["id"], id);
      results.push(reply["result"]);
    }
  }
  return results;
}

function failure(error: unknown): string {
  if (error instanceof DOMException && error.name === "TimeoutError") return "timeout";
  return error instanceof TypeError ? "response_ended" : "infrastructure";
}

interface Step {
  sent: boolean;
  status?: number;
  result?: unknown;
  rpcError?: unknown;
  stream?: unknown[];
}

interface Seen {
  status?: number;
  body?: string;
  stream?: unknown[];
  result?: unknown;
  rpcError?: unknown;
  error?: string;
  sent?: boolean;
  then: Step[];
  refunds?: number;
  fields?: string[] | null;
}

function encoded(value: unknown): Uint8Array {
  return new TextEncoder().encode(JSON.stringify(value));
}

/** What happened to each of the case's later requests: whether the server received it and, when it did not, what the adapter answered. */
async function then(send: Fetch, steps: readonly JsonObject[], written: readonly JsonObject[], sent: unknown[], names: Map<string, unknown>): Promise<Step[]> {
  const seen: Step[] = [];
  for (const [n, step] of steps.entries()) {
    const before = sent.length;
    const body = Object.hasOwn(step, "body")
      ? latin1(text(step["body"] as unknown[]))
      : encoded(named((written[n] as JsonObject)["request"], names));
    let response: Response | null = null;
    try {
      response = await send((step["url"] as string | undefined) ?? `http://agents.test/${step["agent"] as string}`, {
        method: "POST",
        body,
        headers: { "content-type": "application/json" },
      });
    } catch {
      // The server's answer is not stated.
    }
    const record: Step = { sent: sent.length > before };
    if (!record.sent && response !== null) {
      record.status = response.status;
      const body = await response.text();
      const id = (step["request"] as JsonObject)["id"];
      if ((response.headers.get("content-type") ?? "").startsWith("text/event-stream")) {
        record.stream = streamResults(body, id);
        seen.push(record);
        continue;
      }
      const reply = JSON.parse(body) as JsonObject;
      assert.deepStrictEqual(reply["id"], id);
      if (Object.hasOwn(reply, "error")) record.rpcError = reply["error"];
      else record.result = reply["result"];
    }
    seen.push(record);
  }
  return seen;
}

for (const [n, item] of CASES.entries()) {
  test(`wire vector ${n}: ${(item["about"] as string).slice(0, 72)}`, async () => {
    const ledger: string[] = [];
    const sent: unknown[] = [];
    const heard: Array<[unknown, Set<string>]> = [];
    const got: Seen[] = [];
    const written = (WRITTEN["cases"] as JsonObject[])[n] as JsonObject;
    const request = item["request"] as JsonObject;
    const scenario: Scenario = async (session) => {
      ledger.length = 0;
      sent.length = 0;
      heard.length = 0;
      const fixture: Fixture | null =
        item["unchanged"] === true
          ? () => {
              throw new Unchanged();
            }
          : Object.hasOwn(item, "fixture")
            ? () => item["fixture"]
            : item["echo"] === true
              ? (_label, message) => message
              : null;
      const answer = Object.hasOwn(item, "answer") ? text(item["answer"] as unknown[]) : null;
      const drop = (item["drop"] as string | undefined) ?? null;
      const send = wireFetch(session, server(ledger, sent, item["remote"] ?? null, answer, drop, heard), {
        agents: (item["agents"] ?? A2A["agents"]) as Record<string, string>,
        commits: {
          issue_refund: () => {
            if (drop === "down" && ledger.length > 0) throw new Error("the ledger is down");
            return ledger.length;
          },
        },
        ...(fixture === null ? {} : { fixtures: { lookup_order: fixture } }),
      });
      const body = Object.hasOwn(item, "body") ? latin1(text(item["body"] as unknown[])) : encoded(written["request"]);
      const seen: Seen = { then: [] };
      // As a client that gave up does: the request's signal aborts once its exchange ended.
      const exchange = new AbortController();
      try {
        const response = await send((item["url"] as string | undefined) ?? `http://agents.test/${item["agent"] as string}`, {
          method: "POST",
          body,
          headers: [["content-type", "application/json"], ...((item["headers"] ?? []) as Array<[string, string]>)],
          signal: exchange.signal,
        });
        seen.status = response.status;
        const reply = await response.text();
        if (item["verbatim"] === true) seen.body = reply;
        else if ((response.headers.get("content-type") ?? "").startsWith("text/event-stream")) {
          seen.stream = streamResults(reply, request["id"]);
        } else if (response.status === 200) {
          const parsed = JSON.parse(reply) as JsonObject;
          assert.deepStrictEqual(parsed["id"], request["id"]);
          if (Object.hasOwn(parsed, "error")) seen.rpcError = parsed["error"];
          else seen.result = parsed["result"];
        }
      } catch (error) {
        // A client that swallows errors.
        seen.error = failure(error);
      }
      exchange.abort();
      seen.sent = sent.length > 0;
      const names = new Map<string, unknown>();
      if (Object.hasOwn(item, "then")) {
        for (const key of ["result", "rpcError", "stream"] as const) bound(item[key], seen[key], names);
      }
      seen.then = await then(send, (item["then"] ?? []) as JsonObject[], (written["then"] ?? []) as JsonObject[], sent, names);
      seen.refunds = ledger.length;
      if (Object.hasOwn(item, "fields")) seen.fields = receivedFields(item, heard);
      got.push(seen);
      return { done: 1 };
    };
    const fault = item["fault"] as JsonObject;
    // The last arm that ran: the treatment, or a control that failed closed.
    const result = await execute(plan([fault], (item["apiVersion"] as string | undefined) ?? "perturb.dev/v1"), scenario);
    const treated = result.results.at(-1) as Row;
    const seen = got.at(-1) as Seen;
    assert.equal(treated.outcome, item["outcome"], String(treated.error));
    assert.deepStrictEqual(
      treated.events.map((e) => [e.kind, e.name]),
      item["events"],
    );
    if (Object.hasOwn(item, "exposures")) {
      assert.deepStrictEqual(
        treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
        item["exposures"],
      );
    }
    if (Object.hasOwn(item, "issues")) assert.deepStrictEqual([...treated.issues], item["issues"]);
    assert.equal(seen.sent, item["sent"]);
    if (item["outcome"] === "Infrastructure Error") return;
    assert.equal(seen.status, item["status"]);
    assert.equal(seen.error, item["error"]);
    assert.equal(seen.body, item["verbatim"] === true ? text(item["answer"] as unknown[]) : undefined);
    const names = new Map<string, unknown>();
    for (const key of ["result", "rpcError", "stream"] as const) {
      assert.ok(bound(item[key], seen[key], names), `${key}: ${JSON.stringify(seen[key])}`);
    }
    const steps = (item["then"] ?? []) as JsonObject[];
    assert.equal(seen.then.length, steps.length);
    for (const [i, step] of steps.entries()) {
      const record = seen.then[i] as Step;
      assert.equal(record.sent, step["sent"], JSON.stringify(step));
      assert.equal(record.status, step["status"], JSON.stringify(step));
      for (const key of ["result", "rpcError", "stream"] as const) {
        assert.ok(bound(step[key], record[key], names), `${JSON.stringify(step)} got ${JSON.stringify(record)}`);
      }
    }
    if (Object.hasOwn(item, "refunds")) assert.equal(seen.refunds, item["refunds"]);
    if (Object.hasOwn(item, "fields")) assert.deepStrictEqual(seen.fields, item["fields"]);
  });
}

/** The error of the first arm, which builds a wireFetch with options. */
async function refusal(options: object, registered: Record<string, string> = { pay: "write", quote: "read", other: "write" }): Promise<Row> {
  const inner: Fetch = async () => Response.json({});
  const scenario: Scenario = async (session) => {
    wireFetch(session, inner, options as Parameters<typeof wireFetch>[2]);
    return { done: 1 };
  };
  return (await execute(plan([{ operation: "pay", kind: "fail" }]), scenario, registered)).results[0] as Row;
}

test("wireFetch checks its agents, probes and fixtures", async () => {
  const payments = { "http://agents.test/pay": "pay" };
  const probe = { pay: () => 0 };
  const cases: Array<[object, string]> = [
    [{ agents: {} }, "Name at least one A2A agent and its operation"],
    [{}, "Name at least one A2A agent and its operation"],
    [{ agents: { "/pay": "pay" } }, "absolute http or https URL"],
    [{ agents: { "http://agents.test/pay": "pay", "HTTP://Agents.test:80/pay/": "pay" }, commits: probe }, "A2A agent 'HTTP://Agents.test:80/pay/' is named twice"],
    // The endpoint's steps apply to an agent's URL too, and its host must be
    // written in ASCII without a zone.
    [{ agents: { "http://127.0.0.1/pay": "pay", "http://0x7f.1/%70ay": "pay" }, commits: probe }, "is named twice"],
    [{ agents: { "http://\u4f8b\u3048.jp/pay": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "http://\uff21\uff22\uff23.test/pay": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "http://[fe80::1%251]/pay": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "http://agents.test:99999/pay": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "ftp://agents.test/pay": "pay" }, commits: probe }, "absolute http or https URL"],
    // .NET's Uri trims a trailing space and escapes a tab, which urlsplit
    // keeps or strips.
    [{ agents: { "http://agents.test/pay ": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "http://agents.test/p\tay": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "http://agents.test/p\u007fay": "pay" }, commits: probe }, "absolute http or https URL"],
    [{ agents: { "http://agents.test/x": "drop" } }, "A2A agent 'http://agents.test/x' invokes 'drop', which is not registered"],
    // Only the writes of observed agents need a probe.
    [{ agents: { ...payments, "http://agents.test/other": "other" } }, "Provide a commit probe for other, pay"],
    [{ agents: payments, commits: probe, fixtures: { pay: (label: string) => label } }, "A fixture needs a read operation; 'pay' is a write"],
    [{ agents: payments, commits: probe, fixtures: { drop: (label: string) => label } }, "A fixture needs a read operation; 'drop' is not registered"],
    [{ agents: payments, commits: probe, agent: "bad agent" }, "Expected a short ASCII label starting with a letter"],
  ];
  for (const [options, message] of cases) {
    const row = await refusal(options);
    assert.equal(row.outcome, "Infrastructure Error", message);
    assert.ok(String(row.error).includes(message), `${message}: ${String(row.error)}`);
  }
  for (const options of [
    { agents: { "http://agents.test/quote": "quote" } },
    // A host of 4,400 digits is a name: reading it as an address would exceed
    // CPython's limit on integer conversion. .NET's Uri does not parse it.
    { agents: { [`http://${"1".repeat(4400)}/quote`]: "quote" } },
    { agents: { "http://agents.test/pay": "pay", "http://agents.test/quote": "quote" }, commits: probe, fixtures: { quote: (label: string) => label } },
  ]) {
    const row = await refusal(options);
    assert.equal(row.outcome, "Passed", String(row.error));
  }
});

for (const kind of ["task_failed", "task_failed_after_commit", "task_canceled", "task_input_required"]) {
  test(`${kind} acts only on a message through a wireFetch`, async () => {
    const scenario: Scenario = async (session) => {
      try {
        await session.call("pay", async () => "receipt");
      } catch {
        // A framework that swallows errors.
      }
      return { done: 1 };
    };
    const [, treated] = (await execute(plan([{ operation: "pay", kind }]), scenario, { pay: "call" })).results;
    assert.equal(treated?.outcome, "Infrastructure Error");
    assert.ok(
      String(treated?.error).includes(
        `Fault kind '${kind}' acts on a message to a remote A2A agent, so 'pay' must be the operation of an agent that a wireFetch observes`,
      ),
      String(treated?.error),
    );
  });
}

test("the A2A adapter declares where its effects act", () => {
  assert.deepStrictEqual(Object.fromEntries(Object.entries(INTERVENTIONS).map(([kind, h]) => [kind, phaseOf(h)])), {
    task_failed: "admit",
    task_failed_after_commit: "response",
    task_canceled: "response",
    task_input_required: "response",
  });
});

for (const [operation, faults, sends] of [
  // A later rule fails the message before it is sent.
  ["issue_refund", [{ operation: "issue_refund", kind: "fail" }], false],
  // The reply is lost after the write commits, so no failed task arrives.
  ["issue_refund", [{ operation: "issue_refund", kind: "response_loss" }], true],
  // replace answers the read without sending it: the agent never ran it.
  ["lookup_order", [{ operation: "lookup_order", kind: "replace", value: "cached" }], false],
  // timeout ends the read before it is sent.
  ["lookup_order", [{ operation: "lookup_order", kind: "timeout" }], false],
] as const) {
  test(`a task_failed_after_commit records whether the client saw it: ${operation} then ${faults[0].kind}`, async () => {
    const ledger: string[] = [];
    const messages: unknown[] = [];
    const replies: unknown[] = [];
    const scenario: Scenario = async (session) => {
      ledger.length = 0;
      messages.length = 0;
      const send = wireFetch(session, server(ledger, messages), {
        agents: A2A["agents"] as Record<string, string>,
        commits: { issue_refund: () => ledger.length },
      });
      const agent = operation === "issue_refund" ? "refunds" : "orders";
      const request = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-1", role: "ROLE_USER" } } };
      try {
        const response = await send(`http://agents.test/${agent}`, { method: "POST", body: JSON.stringify(request) });
        replies.push(response.status);
        if (response.status === 200) replies.push(((await response.json()) as JsonObject)["result"]);
      } catch (error) {
        replies.push(failure(error));
      }
      return { done: 1 };
    };
    const rules = [{ operation, kind: "task_failed_after_commit" }, ...faults];
    const [, treated] = (await execute(plan(rules, "perturb.dev/v3alpha1"), scenario)).results;
    assert.deepStrictEqual(
      treated?.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
      ["ineffective", "applied"],
    );
    assert.deepStrictEqual([treated?.outcome, treated?.issues], ["Not Exercised", ["unexposed-1"]]);
    assert.equal(messages.length > 0, sends);
    // Nothing the client received says that the agent failed the task.
    assert.ok(!JSON.stringify(replies).includes("TASK_STATE_FAILED"), JSON.stringify(replies));
  });
}

test("a caller's abort after task_failed_after_commit leaves the effect unknown", async () => {
  const [, treated] = (
    await execute(plan([{ operation: "notify", kind: "task_failed_after_commit" }], "perturb.dev/v3alpha1"), async (session) => {
      const hang: Fetch = (_input, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
        });
      const send = wireFetch(session, hang, { agents: { "http://agents.test/notify": "notify" } });
      const request = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-1" } } };
      await assert.rejects(
        send("http://agents.test/notify", { method: "POST", body: JSON.stringify(request), signal: AbortSignal.timeout(50) }),
        (error: Error) => error.name === "TimeoutError",
      );
      return { done: 1 };
    })
  ).results;
  assert.deepStrictEqual(
    treated?.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
    ["unknown"],
  );
});

for (const [first, second] of [
  ["task_failed_after_commit", "task_failed_after_commit"],
  ["task_canceled", "task_input_required"],
]) {
  test(`two response-phase A2A rules cannot meet on one call: ${first} and ${second}`, async () => {
    let started = 0;
    const faults = [
      { operation: "issue_refund", kind: first },
      { operation: "issue_refund", kind: second },
    ];
    await assert.rejects(
      execute(plan(faults, "perturb.dev/v3alpha1"), async () => {
        started += 1;
        return { done: 1 };
      }),
      (error: Error) =>
        error instanceof ValidationError &&
        error.message.includes(
          `Faults 1 (${first}) and 2 (${second}) can act in the response phase of one call of 'issue_refund'`,
        ),
    );
    assert.equal(started, 0);
  });
}

test("an agent's URL and a request's are compared as endpoints", async () => {
  // A path outside ASCII is escaped as UTF-8 and dot segments are removed, in
  // an agent's URL and in a request's; another scheme passes unobserved.
  const statuses: number[] = [];
  const scenario: Scenario = async (session) => {
    const send = wireFetch(session, async () => Response.json({ jsonrpc: "2.0", id: 1, result: {} }), {
      agents: { "http://agents.test/\u30ab\u30fc\u30c8": "pay", "http://agents.test/stage/../quote": "quote" },
    });
    const body = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { role: "ROLE_USER", parts: [] } } });
    for (const url of [
      "http://agents.test/\u30ab\u30fc\u30c8",
      "http://agents.test/%E3%82%AB%E3%83%BC%E3%83%88/",
      "http://agents.test/quote",
      "ftp://other.invalid/x",
      "not a url",
    ]) {
      statuses.push((await send(url, { method: "POST", body })).status);
    }
    return { done: 1 };
  };
  const results = (
    await execute(
      plan([
        { operation: "pay", kind: "fail", limit: 2 },
        { operation: "quote", kind: "fail" },
      ]),
      scenario,
      { pay: "call", quote: "call" },
    )
  ).results;
  assert.deepStrictEqual(
    results.map((r) => [r.outcome, r.error]),
    [
      ["Passed", undefined],
      ["Passed", undefined],
    ],
  );
  assert.deepStrictEqual(statuses, [200, 200, 200, 200, 200, 500, 500, 500, 200, 200]);
});

const BASE = "http://agents.test";
const SEND = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-1", role: "ROLE_USER", parts: [] } } };
const EMPTY: Fetch = async () => Response.json({ jsonrpc: "2.0", id: 1, result: {} });

test("a request reaches an agent at its endpoint, read from the URL as the caller wrote it", async () => {
  // Pairs of an agent's URL and a request's: whether they are one endpoint. A
  // URL object reaches the fetch as its href, and a request's host outside
  // ASCII is compared in its ASCII form.
  const table: Array<[string, string | URL, boolean]> = [
    ["http://[::ffff:1.2.3.4]/a2a", "http://[::ffff:102:304]/a2a", true],
    ["http://[::ffff:1.2.3.4]/a2a", new URL("http://[::ffff:1.2.3.4]/a2a"), true],
    ["http://[1:0:0:1:0:0:0:1]/a2a", "http://[1:0:0:1::1]/a2a", true],
    ["http://[1:0:0:1:0:0:0:1]/a2a", "http://[1::1:0:0:1]/a2a", false],
    ["http://[0:0:1:0:0:1:0:0]/a2a", "http://[::1:0:0:1:0:0]/a2a", true],
    ["http://[1:0:0:0:0:0:0:0]/a2a", "http://[1::]/a2a", true],
    ["http://[::]/a2a", "http://[0:0:0:0:0:0:0:0]/a2a", true],
    ["http://[::1.2.3.4]/a2a", "http://[::102:304]/a2a", true],
    ["http://[A::B]/a2a", "http://[a::b]/a2a", true],
    ["http://127.0.0.1/a2a", "http://2130706433/a2a", true],
    ["http://127.0.0.1/a2a", "http://0177.0.0.1/a2a", true],
    ["http://127.0.0.1/a2a", "http://0X7F.1/a2a", true],
    ["http://127.0.0.1/a2a", "http://127.0.1/a2a", true],
    ["http://0.0.0.1/a2a", "http://256.0.0.1/a2a", false],
    ["http://1.2.4.0/a2a", "http://1.2.3.256/a2a", false],
    ["http://255.255.255.255/a2a", "http://4294967295/a2a", true],
    ["http://127.0.0.1/a2a", "http://127.0.0.1.:80/a2a", false],
    ["http://127.0.0.1/a2a", new URL("http://127.1/a2a"), true],
    ["http://127.0.0.1/a2a", "http://127.0.0.1:080/a2a", true],
    ["http://127.0.0.1/a2a", "http://127.0.0.1:/a2a", true],
    ["https://127.0.0.1/a2a", "https://127.0.0.1:443/a2a", true],
    ["http://127.0.0.1/a2a", "HTTP://user:pw@127.0.0.1/a2a#x", true],
    ["http://127.0.0.1/a2a", "  \t http://127.0.0.1/a2\na", true],
    ["http://127.0.0.1/a2a", "http://127.0.0.1/a/./b/../../a2a/", true],
    ["http://127.0.0.1/a2a", "http://127.0.0.1/a2a%2f", false],
    ["http://127.0.0.1/a%7E2a", "http://127.0.0.1/a~2a", true],
    ["http://127.0.0.1/%zz", "http://127.0.0.1/%25zz", true],
    ["http://127.0.0.1/\u00e9", "http://127.0.0.1/%C3%A9", true],
    ["http://Example.COM/a2a", "http://example.com/a2a", true],
    ["http://A%B/a2a", "http://a%B/a2a", true],
    ["http://A%B/a2a", "http://a%b/a2a", false],
    ["http://xn--xample-9ua.com/a2a", "http://\u00c9XAMPLE.com/a2a", true],
    ["http://[v1.Ab]/a2a", "http://[v1.ab]/a2a", true],
  ];
  const body = JSON.stringify(SEND);
  for (const [agent, url, same] of table) {
    const statuses: number[] = [];
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, EMPTY, { agents: { [agent]: "pay" } });
      statuses.push((await send(url, { method: "POST", body })).status);
      return { done: 1 };
    };
    const results = (await execute(plan([{ operation: "pay", kind: "fail" }]), scenario, { pay: "call" })).results;
    assert.deepStrictEqual(
      results.map((r) => r.error),
      [undefined, undefined],
      agent,
    );
    assert.deepStrictEqual(statuses, [200, same ? 500 : 200], `${agent} then ${String(url)}`);
  }
});

test("an agent's URL that Python's urlsplit refuses names no agent", async () => {
  for (const url of [
    "http://[::1/a2a",
    "http://::1]/a2a",
    "http://a[::1]/a2a",
    "http://[::1]x/a2a",
    "http://[1.2.3.4]/a2a",
    "http://[v1]/a2a",
    "http://[::1%]/a2a",
    "http://[::1%%1]/a2a",
    "http://u[x]@host/a2a",
    "http://ex\u2100ample.com/a2a",
    "http://us\uff1aer@127.0.0.1/a2a",
    "http://127.0.0.1:65536/a2a",
    "http://127.0.0.1:8x/a2a",
    "http:///a2a",
    "//127.0.0.1/a2a",
    "http://[1:2:3:4:5:6:7:8:9]/a2a",
    "http://[1::2::3]/a2a",
    "http://[1:2:3:4:5:6:7::8]/a2a",
    "http://[:1:2:3:4:5:6:7]/a2a",
    "http://[1:2:3:4:5:6:7:]/a2a",
    "http://[12345::]/a2a",
    "http://[::1.2.3]/a2a",
    "http://[::01.2.3.4]/a2a",
    "http://[1:2]/a2a",
  ]) {
    const row = await refusal({ agents: { [url]: "quote" } });
    assert.equal(row.outcome, "Infrastructure Error", url);
    assert.ok(String(row.error).includes("absolute http or https URL"), `${url}: ${String(row.error)}`);
  }
});

test("a message is read from a Request and from a streamed body, and still sent whole", async () => {
  const bodies: string[] = [];
  const text = JSON.stringify(SEND);
  const scenario: Scenario = async (session) => {
    bodies.length = 0;
    const send = wireFetch(
      session,
      async (input, init) => {
        const request = input instanceof Request ? input : new Request(input, init);
        bodies.push(await request.text());
        return Response.json({ jsonrpc: "2.0", id: 1, result: {} });
      },
      { agents: { [`${BASE}/pay`]: "pay" } },
    );
    await send(new Request(`${BASE}/pay`, { method: "POST", body: text }));
    const stream = new Blob([text]).stream();
    await send(`${BASE}/pay`, { method: "post", body: stream, duplex: "half" } as RequestInit);
    await send(`${BASE}/pay`, { method: "POST", body: new Blob([text]) });
    return { done: 1 };
  };
  const [control, treated] = (await execute(plan([{ operation: "pay", kind: "delay", ms: 1 }]), scenario, { pay: "call" })).results;
  assert.equal(control?.outcome, "Passed");
  assert.deepStrictEqual(
    treated?.events.map((e) => [e.kind, e.name]),
    [
      ["call", "pay"],
      ["inject", "delay"],
      ["call", "pay"],
      ["call", "pay"],
    ],
  );
  assert.deepStrictEqual(bodies, Array(3).fill(text));
});

test("a write's answer is read whole before its commit probe runs", async () => {
  // The agent commits once it has written the whole body, as an agent that
  // streams its answer may.
  const scenario: Scenario = async (session) => {
    let paid = 0;
    const send = wireFetch(
      session,
      async () => {
        const body = new ReadableStream<Uint8Array>({
          async pull(controller) {
            await new Promise((resolve) => setTimeout(resolve, 5));
            paid += 1;
            controller.enqueue(new TextEncoder().encode('{"jsonrpc":"2.0","id":1,"result":{}}'));
            controller.close();
          },
        });
        return new Response(body, {
          headers: { "content-type": "application/json", "content-length": "36", "content-encoding": "identity" },
        });
      },
      { agents: { [`${BASE}/pay`]: "pay" }, commits: { pay: () => paid } },
    );
    const response = await send(`${BASE}/pay`, { method: "POST", body: JSON.stringify(SEND) });
    assert.deepStrictEqual(
      [response.headers.get("content-length"), response.headers.get("content-encoding"), response.headers.get("content-type")],
      [null, null, "application/json"],
    );
    assert.deepStrictEqual(await response.json(), { jsonrpc: "2.0", id: 1, result: {} });
    return { done: 1 };
  };
  const [control] = (await execute(plan([{ operation: "pay", kind: "fail", start: 2 }]), scenario, { pay: "write" })).results;
  assert.deepStrictEqual([control?.outcome, control?.error], ["Passed", undefined]);
  assert.deepStrictEqual(
    control?.events.map((e) => [e.kind, e.name]),
    [
      ["call", "pay"],
      ["commit", "pay"],
    ],
  );
});

test("a lost response fails as fetch fails when the agent closes the connection", async () => {
  const seen: unknown[] = [];
  await execute(
    plan([{ operation: "pay", kind: "response_loss" }]),
    async (session) => {
      let paid = 0;
      const answer: Fetch = async () => {
        paid += 1;
        return new Response('{"jsonrpc":"2.0","id":1,"result":{}}', { headers: { "content-type": "application/json" } });
      };
      const send = wireFetch(session, answer, { agents: { [`${BASE}/pay`]: "pay" }, commits: { pay: () => paid } });
      await send(`${BASE}/pay`, { method: "POST", body: JSON.stringify(SEND) }).catch((error: unknown) => seen.push(error));
      return { done: 1 };
    },
    { pay: "write" },
  );
  assert.equal(seen.length, 1);
  assert.deepEqual(rejection(seen[0]), rejection(await disconnected("before")));
});

test("a write that its agent answers without a change records no commit", async () => {
  const scenario: Scenario = async (session) => {
    const send = wireFetch(session, EMPTY, { agents: { [`${BASE}/pay`]: "pay" }, commits: { pay: () => ({ paid: 0 }) } });
    await send(`${BASE}/pay`, { method: "POST", body: JSON.stringify(SEND) });
    return { done: 1 };
  };
  const [control] = (await execute(plan([{ operation: "pay", kind: "fail", start: 2 }]), scenario, { pay: "write" })).results;
  assert.deepStrictEqual(
    [control?.outcome, control?.events.map((e) => [e.kind, e.name])],
    ["Passed", [["call", "pay"]]],
  );
});

test("a message's answer without a body passes as it is", async () => {
  for (const status of [204, 205, 304]) {
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, async () => new Response(null, { status, statusText: "Done" }), { agents: { [`${BASE}/pay`]: "pay" } });
      const response = await send(`${BASE}/pay`, { method: "POST", body: JSON.stringify(SEND) });
      assert.deepStrictEqual([response.status, response.statusText, response.body], [status, "Done", null]);
      return { done: 1 };
    };
    const [control] = (await execute(plan([{ operation: "pay", kind: "fail", start: 2 }]), scenario, { pay: "call" })).results;
    assert.equal(control?.outcome, "Passed", String(control?.error));
  }
});

test("replace writes a fixture's answer as Python's compact JSON and keeps an id's integer exact", async () => {
  const texts: unknown[] = [];
  const answers: unknown[] = [
    [0.5, 1.5e-7, 1e21, 2 ** 53, -0, 123.0, 1e16, -2.5e-5, 0.0001, NaN, -Infinity],
    [true, null, "\u00e9\n\u2028\"\\\x7f", 10n ** 20n, { a: [1, { b: false }], "": "x" }],
    undefined,
  ];
  const scenario: Scenario = async (session) => {
    if (!session.treatment) return { done: 1 };
    let n = 0;
    const send = wireFetch(session, EMPTY, { agents: { [`${BASE}/lookup`]: "lookup" }, fixtures: { lookup: () => answers[n++] } });
    const id = "1".repeat(30);
    for (let i = 0; i < answers.length; i += 1) {
      const response = await send(`${BASE}/lookup`, {
        method: "POST",
        body: `{"jsonrpc":"2.0","id":${id},"method":"SendMessage","params":{"message":{"messageId":"m-1"}}}`,
      });
      const raw = await response.text();
      assert.ok(raw.includes(`"id":${id}`), raw);
      const result = (JSON.parse(raw) as { result: { message: { parts: Array<{ text: string }> } } }).result;
      texts.push((result.message.parts[0] as { text: string }).text);
    }
    return { done: 1 };
  };
  await execute(plan([{ operation: "lookup", kind: "replace", value: "x", limit: 3 }]), scenario, { lookup: "read" });
  assert.deepStrictEqual(texts, [
    "[0.5,1.5e-07,1e+21,9007199254740992.0,0,123,1e+16,-2.5e-05,0.0001,NaN,-Infinity]",
    '[true,null,"\\u00e9\\n\\u2028\\"\\\\\\u007f",100000000000000000000,{"a":[1,{"b":false}],"":"x"}]',
    "null",
  ]);
});

test("replace answers a fixture's object, and a bigint in it, as the JSON-RPC result itself", async () => {
  let reply: unknown = null;
  const scenario: Scenario = async (session) => {
    if (!session.treatment) return { done: 1 };
    const send = wireFetch(session, EMPTY, {
      agents: { [`${BASE}/lookup`]: "lookup" },
      fixtures: { lookup: (_label, message) => ({ task: { id: "t", big: 2n ** 64n, message } }) },
    });
    const response = await send(`${BASE}/lookup`, {
      method: "POST",
      body: '{"jsonrpc":"2.0","id":"r","method":"SendMessage","params":{"message":{"messageId":"m-1","n":18446744073709551616,"m":1.5}}}',
    });
    reply = await response.text();
    return { done: 1 };
  };
  await execute(plan([{ operation: "lookup", kind: "replace", value: "x" }]), scenario, { lookup: "read" });
  assert.equal(
    reply,
    '{"jsonrpc":"2.0","id":"r","result":{"task":{"id":"t","big":18446744073709551616,"message":{"messageId":"m-1","n":18446744073709551616,"m":1.5}}}}',
  );
});

test("a message is read as Python's json.loads reads its bytes with surrogateescape", async () => {
  // Each body against what Python's adapter does with it: observes the
  // message, refuses it because it could not write it back, or passes it
  // unobserved as no message.
  const encoder = new TextEncoder();
  const whole = encoder.encode(JSON.stringify(SEND));
  const within = (...pieces: Array<number | string>): Uint8Array =>
    Uint8Array.from([
      ...encoder.encode('{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"'),
      ...pieces.flatMap((p) => (typeof p === "number" ? [p] : [...encoder.encode(p)])),
      ...encoder.encode('"}}}'),
    ]);
  const table: Array<[Uint8Array, "observed" | "refused" | "unobserved"]> = [
    // Overlong forms, encoded surrogates and code points past U+10FFFF are
    // bytes that are not UTF-8, so lone surrogates.
    [within(0xc0, 0x80), "refused"],
    [within(0xc2, 0x80), "observed"],
    [within(0xe0, 0x80, 0xaf), "refused"],
    [within(0xe0, 0xa0, 0x80), "observed"],
    [within(0xed, 0xa0, 0x80), "refused"],
    [within(0xed, 0x9f, 0xbf), "observed"],
    [within(0xf0, 0x80, 0x80, 0xaf), "refused"],
    [within(0xf0, 0x90, 0x80, 0x80), "observed"],
    [within(0xf4, 0x90, 0x80, 0x80), "refused"],
    [within(0xf4, 0x8f, 0xbf, 0xbf), "observed"],
    // In Python an escaped high surrogate and a byte that is not UTF-8 are two
    // lone surrogates; joined in a JavaScript string they would look like one
    // character. An escaped high surrogate joins only an escaped low one.
    [within("\\ud800", 0x80), "refused"],
    [within("\\ud800\\ue000"), "refused"],
    [within("\\ud83d\\ude00"), "observed"],
    [within("\u{1F600}"), "observed"],
    // Only spaces, tabs and line ends may surround the value, and a string
    // holds no raw control character.
    [Uint8Array.from([...whole, ...encoder.encode(" \r\n\t")]), "observed"],
    [Uint8Array.from([...whole, ...encoder.encode(" x")]), "unobserved"],
    [Uint8Array.from([0x0c, ...whole]), "unobserved"],
    [within(0x01), "unobserved"],
  ];
  const got: string[] = [];
  for (const [body] of table) {
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, EMPTY, { agents: { [`${BASE}/pay`]: "pay" } });
      await send(`${BASE}/pay`, { method: "POST", body }).catch(() => null);
      return { done: 1 };
    };
    const [control] = (await execute(plan([{ operation: "pay", kind: "fail", start: 2 }]), scenario, { pay: "call" })).results;
    const outcome = control?.outcome as string;
    got.push(
      outcome === "Infrastructure Error"
        ? "refused"
        : outcome !== "Passed"
          ? outcome
          : (control?.events.length ?? 0) > 0
            ? "observed"
            : "unobserved",
    );
  }
  assert.deepStrictEqual(
    got,
    table.map(([, expected]) => expected),
  );
});

test("exploration fails a remote agent's task unasked", async () => {
  // A client that takes any answer to its message as the task done, and one
  // that reads the task's state. Only the failed task, which the adapter
  // offers, reaches the broken client as done when the agent never ran it.
  const delegated = Experiment.parse(
    {
      apiVersion: "perturb.dev/v1",
      name: "delegated-task",
      target: "delegated",
      hypothesis: "The client believes a task done only when the agent ran it.",
      trials: 1,
      seed: 0,
      faults: [{ operation: "notify", kind: "fail" }],
      checks: [{ kind: "max", metric: "wrong", limit: 0 }],
    },
    { custom: CUSTOM },
  );
  const delegating =
    (fixed: boolean): Scenario =>
    async (session) => {
      let ran = false;
      const agent: Fetch = async (_input, init) => {
        const message = loads(await bytesOf(init)) as JsonObject;
        ran = true;
        const task = { id: "t-1", contextId: "c-1", status: { state: "TASK_STATE_COMPLETED" } };
        return Response.json({ jsonrpc: "2.0", id: message["id"], result: { task } });
      };
      const send = wireFetch(session, agent, { agents: { [`${BASE}/notify`]: "notify" } });
      let believed = false;
      try {
        const response = await send(`${BASE}/notify`, { method: "POST", body: JSON.stringify(SEND) });
        const reply = response.ok ? ((await response.json()) as { result?: { task?: { status?: { state?: string } } } }) : null;
        believed = reply !== null && (!fixed || reply.result?.task?.status?.state === "TASK_STATE_COMPLETED");
      } catch (failure) {
        if (failure instanceof ExperimentStopped || session.signal.aborted) throw failure;
      }
      return { wrong: Number(believed && !ran) };
    };
  const search = (fixed: boolean) =>
    explore(delegated, delegating(fixed), {
      target: "delegated",
      operations: { notify: "call" },
      variant: fixed ? "fixed" : "broken",
      interventions: INTERVENTIONS,
    });
  const short = (found: Awaited<ReturnType<typeof search>>) =>
    found.candidates.map((c) => [c.verdict, ...c.faults.map((f) => `${f.kind} ${f.invocation}`)]);
  const broken = await search(false);
  assert.deepStrictEqual(
    [broken.verdict, short(broken)],
    [
      "violation",
      [
        ["passed", "fail 1"],
        ["passed", "timeout 1"],
        ["passed", "task_canceled 1"],
        ["violation", "task_failed 1"],
        ["passed", "task_failed_after_commit 1"],
        ["passed", "task_input_required 1"],
      ],
    ],
  );
  const fixed = await search(true);
  assert.deepStrictEqual(
    [fixed.verdict, short(fixed).map(([verdict]) => verdict)],
    ["passed", ["passed", "passed", "passed", "passed", "passed", "passed"]],
  );
});

test("a batch with a message of either protocol fails closed, and a notification passes unobserved", async () => {
  // As Python reads them: a JSON-RPC batch fails closed when it holds a
  // message of protocol 1.0 or 0.3, and a message without an id is a
  // notification, which answers nothing a fault could change.
  const table: Array<[unknown, "observed" | "refused" | "unobserved"]> = [
    [SEND, "observed"],
    [[{ jsonrpc: "2.0", id: 2, method: "message/send", params: { message: { messageId: "m-2" } } }], "refused"],
    [[{ jsonrpc: "2.0", id: 3, method: "GetTask", params: { id: "t" } }, SEND], "refused"],
    [[{ jsonrpc: "2.0", id: 3, method: "GetTask", params: { id: "t" } }], "unobserved"],
    [{ jsonrpc: "2.0", method: "SendMessage", params: { message: { messageId: "m-3" } } }, "unobserved"],
  ];
  const got: string[] = [];
  for (const [body] of table) {
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, EMPTY, { agents: { [`${BASE}/pay`]: "pay" } });
      await send(`${BASE}/pay`, { method: "POST", body: JSON.stringify(body) });
      return { done: 1 };
    };
    const [control] = (await execute(plan([{ operation: "pay", kind: "fail", start: 2 }]), scenario, { pay: "call" })).results;
    const outcome = control?.outcome as string;
    got.push(outcome === "Infrastructure Error" ? "refused" : (control?.events.length ?? 0) > 0 ? "observed" : "unobserved");
  }
  assert.deepStrictEqual(
    got,
    table.map(([, expected]) => expected),
  );
});

test("only a GetTask's historyLength decides whether the adapter answers it", async () => {
  // Python ignores historyLength in the other task methods, so a CancelTask
  // or SubscribeToTask about the failed task is answered whatever it states.
  const replies: unknown[] = [];
  let forwarded = 0;
  const scenario: Scenario = async (session) => {
    const send = wireFetch(
      session,
      async (_input, init) => {
        const message = loads(await bytesOf(init)) as JsonObject;
        if (message["method"] !== "SendMessage") forwarded += 1;
        return Response.json({ jsonrpc: "2.0", id: message["id"], result: {} });
      },
      { agents: { [`${BASE}/notify`]: "notify" } },
    );
    const message = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-2", taskId: "task-9" } } };
    await send(`${BASE}/notify`, { method: "POST", body: JSON.stringify(message) });
    if (!session.treatment) return { done: 1 };
    for (const [method, history] of [
      ["CancelTask", "1.5"],
      ["SubscribeToTask", "-1"],
      ["CancelTask", '"x"'],
    ]) {
      const body = `{"jsonrpc":"2.0","id":7,"method":"${method}","params":{"id":"task-9","historyLength":${history}}}`;
      const response = await send(`${BASE}/notify`, { method: "POST", body });
      replies.push(((await response.json()) as JsonObject)["error"]);
    }
    return { done: 1 };
  };
  const [, treated] = (await execute(plan([{ operation: "notify", kind: "task_failed" }]), scenario)).results;
  assert.deepStrictEqual([treated?.outcome, treated?.error, forwarded], ["Passed", undefined, 0]);
  assert.deepStrictEqual(replies, [
    { code: -32002, message: "Task cannot be canceled" },
    { code: -32004, message: "Task task-9 is in terminal state: TASK_STATE_FAILED" },
    { code: -32002, message: "Task cannot be canceled" },
  ]);
});

const GET = (params: string): Uint8Array => latin1(`{"jsonrpc":"2.0","id":9,"method":"GetTask","params":{"id":"task-9"${params}}}`);

test("a GetTask's historyLength is an integer as Python reads it", async () => {
  // The last value of a repeated property counts, and a number with a
  // fraction or an exponent is a float even when it is whole.
  const table: Array<[string, boolean | null]> = [
    ["", true],
    [',"historyLength":0', false],
    [',"historyLength":-0', false],
    [',"historyLength":2', true],
    [',"historyLength":1.0', null],
    [',"historyLength":0e0', null],
    [',"historyLength":0E+1', null],
    [',"historyLength":-0.0', null],
    [',"historyLength":1.0,"historyLength":0', false],
    [',"historyLength":0,"historyLength":1.0', null],
    [',"historyLength":0,"historyLength":null', true],
    [',"historyLength":{"x":1.5},"historyLength":3', true],
    [',"historyLength":2147483647', true],
    [',"historyLength":2147483648', null],
    [',"historyLength":9007199254740993', null],
    [',"historyLength":false', null],
  ];
  const seen: Array<boolean | null> = [];
  const scenario: Scenario = async (session) => {
    let forwarded = 0;
    const send = wireFetch(
      session,
      async (_input, init) => {
        const message = loads(await bytesOf(init)) as JsonObject;
        if (message["method"] === "GetTask") forwarded += 1;
        return Response.json({ jsonrpc: "2.0", id: message["id"], result: {} });
      },
      { agents: { "http://agents.test/notify": "notify" } },
    );
    const message = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-2", taskId: "task-9" } } };
    await send("http://agents.test/notify", { method: "POST", body: JSON.stringify(message) });
    if (!session.treatment) return { done: 1 };
    for (const [params] of table) {
      const before = forwarded;
      const response = await send("http://agents.test/notify", { method: "POST", body: GET(params) });
      const reply = (await response.json()) as JsonObject;
      seen.push(forwarded > before ? null : Object.hasOwn(reply["result"] as JsonObject, "history"));
    }
    return { done: 1 };
  };
  const [, treated] = (await execute(plan([{ operation: "notify", kind: "task_failed" }]), scenario)).results;
  assert.deepStrictEqual([treated?.outcome, treated?.error], ["Passed", undefined]);
  assert.deepStrictEqual(seen, table.map(([, history]) => history));
});

// Answers to a message and the ids that task_failed_after_commit takes from
// each: null where the answer is not a JSON-RPC result, which reaches the
// client as it is, and null in place of an id that the answer does not give,
// for which the failed task takes a made-up task id and the message's
// context. Python's _remote and _events give the same on the same bytes.
const RESULT = (body: string): string => `{"jsonrpc":"2.0","id":1,"result":${body}}`;
const TASK = RESULT('{"task":{"id":"t","contextId":"c"}}');
const ANSWERS: ReadonlyArray<readonly [string, string, string | Uint8Array, readonly [string | null, string | null] | null, number?]> = [
  ["a JSON body", "application/json", TASK, ["t", "c"]],
  ["a media type in capitals with a parameter", "Application/JSON ; charset=utf-8", TASK, ["t", "c"]],
  ["a byte order mark", "application/json", `\ufeff${TASK}`, ["t", "c"]],
  ["two byte order marks", "application/json", `\ufeff\ufeff${TASK}`, null],
  ["a byte that is not UTF-8 in an id", "application/json", latin1(RESULT('{"task":{"id":"t\xff","contextId":"c"}}')), ["t\ufffd", "c"]],
  ["an error beside the result", "application/json", '{"jsonrpc":"2.0","id":1,"result":{},"error":null}', null],
  ["no result", "application/json", '{"jsonrpc":"2.0","id":1}', null],
  ["a result that is no object", "application/json", RESULT("[1]"), [null, null]],
  ["a result of null", "application/json", RESULT("null"), [null, null]],
  ["NaN", "application/json", RESULT('{"n":NaN}'), null],
  ["an integer beyond any double", "application/json", RESULT(`{"n":1${"0".repeat(400)}}`), [null, null]],
  ["an integer of 5000 digits", "application/json", RESULT(`{"n":${"9".repeat(5000)}}`), [null, null]],
  ["a number past the largest double", "application/json", RESULT('{"n":1e400}'), [null, null]],
  ["trailing text", "application/json", `${TASK} x`, null],
  ["a status other than 200", "application/json", TASK, null, 201],
  ["a message's ids", "application/json", RESULT('{"message":{"taskId":"t","contextId":"c"}}'), ["t", "c"]],
  ["an empty id, skipped", "application/json", RESULT('{"task":{"id":"","contextId":"c"}}'), [null, "c"]],
  ["an id that is no string, skipped", "application/json", RESULT('{"task":{"id":7,"contextId":"c"}}'), [null, "c"]],
  ["an id that is a lone surrogate, skipped", "application/json", RESULT('{"task":{"id":"\\udc00","contextId":"c"}}'), [null, "c"]],
  ["an id that is a pair of surrogates", "application/json", RESULT('{"task":{"id":"\\ud83d\\ude00","contextId":"c"}}'), ["\u{1f600}", "c"]],
  ["a stream", "text/event-stream", `data: ${RESULT('{"statusUpdate":{"taskId":"t","contextId":"c"}}')}\n\n`, ["t", "c"]],
  ["a stream's media type in capitals", "Text/Event-Stream", `data: ${TASK}\n\n`, ["t", "c"]],
  ["a stream with CR line ends", "text/event-stream", `data: ${TASK}\r\r`, ["t", "c"]],
  ["a stream with CRLF line ends", "text/event-stream", `data: ${TASK}\r\n\r\n`, ["t", "c"]],
  ["a data line without a space", "text/event-stream", `data:${TASK}\n\n`, ["t", "c"]],
  ["a data line with two spaces", "text/event-stream", `data:  ${TASK}\n\n`, ["t", "c"]],
  ["data over two lines", "text/event-stream", 'data: {"jsonrpc":"2.0","id":1,\ndata: "result":{"task":{"id":"t"}}}\n\n', ["t", null]],
  ["comments and other fields", "text/event-stream", `: hi\nevent: x\nid: 3\ndata: ${TASK}\n\n`, ["t", "c"]],
  ["a field named data with a suffix", "text/event-stream", `datax: 1\ndata: ${TASK}\n\n`, ["t", "c"]],
  ["an unterminated event", "text/event-stream", `data: ${TASK}\n`, null],
  ["no event", "text/event-stream", "\n\n", null],
  ["an event that is no result", "text/event-stream", `data: ${TASK}\n\ndata: {"jsonrpc":"2.0","id":1,"error":{}}\n\n`, null],
  ["a later event's id", "text/event-stream", `data: ${RESULT('{"task":{"id":"","contextId":"c"}}')}\n\ndata: ${RESULT('{"artifactUpdate":{"taskId":"t2","contextId":"c2"}}')}\n\n`, ["t2", "c"]],
  ["the first event's ids", "text/event-stream", `data: ${TASK}\n\ndata: ${RESULT('{"artifactUpdate":{"taskId":"t2","contextId":"c2"}}')}\n\n`, ["t", "c"]],
  ["an empty event before one", "text/event-stream", `\n\ndata: ${TASK}\n\n`, ["t", "c"]],
  ["a stream's media type with a space before its parameter", "text/event-stream ; charset=utf-8", `data: ${TASK}\n\n`, ["t", "c"]],
  ["a stream sent as JSON", "application/json", `data: ${TASK}\n\n`, null],
];

test("task_failed_after_commit reads the agent's answer as Python reads it", async () => {
  for (const [about, media, body, expected, status] of ANSWERS) {
    const ids: unknown[] = [];
    const scenario: Scenario = async (session) => {
      const answer = async (): Promise<Response> =>
        new Response(typeof body === "string" ? body : new Blob([body as Uint8Array<ArrayBuffer>]), { status: status ?? 200, headers: { "content-type": media } });
      const send = wireFetch(session, answer, { agents: { "http://agents.test/notify": "notify" } });
      const message = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-1", contextId: "mc" } } };
      const response = await send("http://agents.test/notify", { method: "POST", body: JSON.stringify(message) });
      const bytes = new Uint8Array(await response.arrayBuffer());
      const reply = new TextDecoder().decode(bytes);
      if (session.treatment) {
        const task = reply.includes("TASK_STATE_FAILED") ? ((JSON.parse(reply) as JsonObject)["result"] as JsonObject)["task"] : null;
        ids.push(isObject(task) ? [task["id"], task["contextId"]] : bytes);
      }
      return { done: 1 };
    };
    const experiment = plan([{ operation: "notify", kind: "task_failed_after_commit" }], "perturb.dev/v3alpha1");
    const [, treated] = (await execute(experiment, scenario)).results;
    const exposure = treated?.events.find((e) => e.kind === "inject")?.exposure;
    if (expected === null) {
      // The answer reaches the client unchanged.
      const unchanged = typeof body === "string" ? new TextEncoder().encode(body) : body;
      assert.deepStrictEqual([exposure, ids], ["ineffective", [unchanged]], about);
      continue;
    }
    const [task, context] = ids[0] as [string, string];
    const made = /^[0-9a-f]{32}$/.test(task) ? null : task;
    assert.deepStrictEqual([exposure, made, context], ["applied", expected[0], expected[1] ?? "mc"], about);
  }
});

const AGENT_URL = "http://agents.test/agents/refunds";

const CARD = AgentCard.fromJSON({
  name: "refunds",
  description: "Issues a refund.",
  version: "1.0.0",
  supportedInterfaces: [{ url: AGENT_URL, protocolBinding: "JSONRPC", protocolVersion: "1.0" }],
  capabilities: { streaming: true },
  defaultInputModes: ["text/plain"],
  defaultOutputModes: ["text/plain"],
  skills: [{ id: "issue_refund", name: "issue_refund", description: "Issues a refund.", tags: ["refunds"] }],
});

/**
 * A remote agent that runs one refund tool: the task's text is the tool's
 * arguments as JSON, and the tool's result is the task's artifact, as
 * integrations/agents/refund_agent.py's Delegate runs it.
 */
class Delegate implements AgentExecutor {
  constructor(private readonly tool: (args: JsonObject) => Promise<string>) {}

  async execute(context: RequestContext, bus: ExecutionEventBus): Promise<void> {
    const { taskId, contextId } = context;
    const message = context.userMessage;
    const status = (state: TaskState, text?: string): void => {
      const said = text === undefined ? undefined : Message.fromJSON({ messageId: `${taskId}-status`, contextId, taskId, role: "ROLE_AGENT", parts: [{ text }] });
      bus.publish(AgentEvent.statusUpdate({ taskId, contextId, status: { state, message: said, timestamp: undefined }, metadata: undefined }));
    };
    bus.publish(
      AgentEvent.task({
        id: taskId,
        contextId,
        status: { state: TaskState.TASK_STATE_SUBMITTED, message: undefined, timestamp: undefined },
        artifacts: [],
        history: [message],
        metadata: undefined,
      }),
    );
    status(TaskState.TASK_STATE_WORKING);
    let result: string;
    try {
      const part = message.parts[0]?.content;
      result = await this.tool(JSON.parse(part?.$case === "text" ? part.value : "") as JsonObject);
    } catch {
      status(TaskState.TASK_STATE_FAILED, "rejected: the task is not the tool's arguments as JSON");
      bus.finished();
      return;
    }
    bus.publish(
      AgentEvent.artifactUpdate({
        taskId,
        contextId,
        artifact: { artifactId: `${taskId}-result`, name: "", description: "", parts: [{ content: { $case: "text", value: result }, metadata: undefined, filename: "", mediaType: "" }], metadata: undefined, extensions: [] },
        append: false,
        lastChunk: true,
        metadata: undefined,
      }),
    );
    status(TaskState.TASK_STATE_COMPLETED);
    bus.finished();
  }

  async cancelTask(): Promise<void> {
    throw new Error("A refund task cannot be canceled");
  }
}

/**
 * The agent's JSON-RPC endpoint as the SDK's Express handler serves it: a
 * stream as server-sent events, and an error before a stream's first event as
 * a JSON-RPC error.
 */
function endpointOf(handler: JsonRpcTransportHandler): Fetch {
  return async (_input, init) => {
    const body = JSON.parse(new TextDecoder().decode(await bytesOf(init))) as JsonObject;
    const answer = await handler.handle(body, new ServerCallContext());
    if (!(Symbol.asyncIterator in answer)) return Response.json(answer);
    const events = answer[Symbol.asyncIterator]();
    let first: IteratorResult<unknown, void>;
    try {
      first = await events.next();
    } catch (error) {
      return Response.json({ jsonrpc: "2.0", id: body["id"] ?? null, error: JsonRpcTransportHandler.mapToJSONRPCError(error) });
    }
    let text = first.done === true ? "" : formatSSEEvent(first.value);
    for (let next = await events.next(); next.done !== true; next = await events.next()) text += formatSSEEvent(next.value);
    return new Response(text, { status: 200, headers: { "content-type": "text/event-stream" } });
  };
}

async function sendRefund(client: Client, text: string): Promise<string> {
  const tasks: string[] = [];
  const request = { message: Message.fromJSON({ messageId: "m-1", role: "ROLE_USER", parts: [{ text }] }) };
  for await (const event of client.sendMessageStream(request as Parameters<Client["sendMessageStream"]>[0])) {
    if (event.payload?.$case === "task") tasks.push(event.payload.value.id);
  }
  return tasks[0] as string;
}

/**
 * The state and history that GetTask reads, and the errors that CancelTask
 * and SubscribeToTask raise, by class.
 */
async function observe(client: Client, task: string): Promise<unknown[]> {
  const error = async (call: () => Promise<unknown>): Promise<string | null> => {
    try {
      await call();
    } catch (raised) {
      return (raised as Error).constructor.name;
    }
    return null;
  };
  const get = (history?: number) =>
    client.getTask(GetTaskRequest.fromJSON(history === undefined ? { id: task } : { id: task, historyLength: history }));
  const found = await error(() => get());
  if (found !== null) return [found];
  const whole = await get();
  const short = await get(0);
  return [
    taskStateToJSON(whole.status?.state ?? TaskState.TASK_STATE_UNSPECIFIED),
    whole.history.length,
    short.history.length,
    await error(() => client.cancelTask({ id: task } as Parameters<Client["cancelTask"]>[0])),
    await error(async () => {
      for await (const _ of client.resubscribeTask({ id: task } as Parameters<Client["resubscribeTask"]>[0])) {
        // Drain the stream.
      }
    }),
  ];
}

for (const kind of ["task_failed", "task_failed_after_commit"]) {
  test(`the A2A SDK reads a task that ${kind} failed as a task the agent failed`, async () => {
    // Through wireFetch, the A2A JavaScript SDK's client reads a task that
    // the fault failed as it reads a task that the agent itself failed, while
    // the agent knows the task as it is: completed, or not at all.
    const ledger: string[] = [];
    const seen: Array<Record<string, unknown>> = [];
    const scenario = async (session: Session) => {
      ledger.length = 0;
      const tool = async (args: JsonObject): Promise<string> => {
        ledger.push(String(args["order_id"]));
        return "refunded";
      };
      const agent = endpointOf(new JsonRpcTransportHandler(new DefaultRequestHandler(CARD, new InMemoryTaskStore(), new Delegate(tool))));
      const through = wireFetch(session, agent, { agents: { [AGENT_URL]: "issue_refund" }, commits: { issue_refund: () => ledger.length } });
      const client = await new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: through as typeof fetch })] }).createFromAgentCard(CARD);
      const direct = await new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: agent as typeof fetch })] }).createFromAgentCard(CARD);
      const task = await sendRefund(client, JSON.stringify({ order_id: "order-1", amount_cents: 3500 }));
      // A task that the agent itself fails: its text is not the tool's arguments.
      const rejected = await sendRefund(direct, "refund order-1");
      seen.push({
        client: await observe(client, task),
        agent: await observe(direct, task),
        failed: await observe(direct, rejected),
        refunds: ledger.length,
      });
      return { done: 1 };
    };
    const [control, treated] = (await execute(plan([{ operation: "issue_refund", kind }], "perturb.dev/v3alpha1"), scenario)).results;
    const after = kind === "task_failed_after_commit";
    assert.deepStrictEqual(
      treated?.events.map((e) => e.kind),
      ["call", "inject", ...(after ? ["commit"] : [])],
    );
    const errors = ["JsonRpcTaskNotCancelableError", "JsonRpcUnsupportedOperationError"];
    const completed = ["TASK_STATE_COMPLETED", 1, 0, ...errors];
    const [, treatment] = seen as [Record<string, unknown>, Record<string, unknown>];
    // The agent's own failure, which the fault imitates. The SDK's server
    // keeps the status message in the history too, which the A2A Python SDK's
    // server, whose answers the adapter gives, does not; the errors are the
    // same, though worded otherwise.
    assert.deepStrictEqual(treatment["failed"], ["TASK_STATE_FAILED", 2, 0, ...errors]);
    assert.deepStrictEqual(treatment["client"], ["TASK_STATE_FAILED", 1, 0, ...errors]);
    // The agent knows otherwise: the write ran and completed, or never arrived.
    if (after) {
      assert.deepStrictEqual(treatment["agent"], completed);
      assert.equal(treatment["refunds"], 1);
    } else {
      assert.deepStrictEqual(treatment["agent"], ["JsonRpcTaskNotFoundError"]);
      assert.equal(treatment["refunds"], 0);
    }
    // Without a fault, the client and the agent agree.
    assert.deepStrictEqual((seen[0] as Record<string, unknown>)["client"], completed);
    assert.deepStrictEqual((seen[0] as Record<string, unknown>)["agent"], completed);
    assert.deepStrictEqual([control?.outcome, treated?.outcome], ["Passed", "Passed"]);
  });
}

for (const kind of ["late", "timeout"]) {
  test(`a refund message that ${kind} ends reaches the A2A SDK's agent ${kind === "late" ? "after its client gave up" : "never"} (#105)`, async () => {
    // The client that sends the refund again after it failed. late holds the
    // streaming message until just before the retry and then sends it, so the
    // agent refunds twice and its stream is read to the end; timeout, the
    // negative control, never sends it.
    const seen: Array<[unknown[], number]> = [];
    const scenario = async (session: Session) => {
      const ledger: string[] = [];
      const results: unknown[] = [];
      const tool = async (args: JsonObject): Promise<string> => {
        ledger.push(String(args["order_id"]));
        return "refunded";
      };
      const agent = endpointOf(new JsonRpcTransportHandler(new DefaultRequestHandler(CARD, new InMemoryTaskStore(), new Delegate(tool))));
      const through = wireFetch(session, agent, { agents: { [AGENT_URL]: "issue_refund" }, commits: { issue_refund: () => ledger.length } });
      const client = await new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: through as typeof fetch })] }).createFromAgentCard(CARD);
      const refund = JSON.stringify({ order_id: "order-1", amount_cents: 3500 });
      try {
        results.push(typeof (await sendRefund(client, refund)));
      } catch (error) {
        results.push((error as Error).name);
        results.push(typeof (await sendRefund(client, refund)));
      }
      seen.push([results, ledger.length]);
      return { done: 1 };
    };
    const fault = kind === "late" ? { operation: "issue_refund", kind, calls: 1 } : { operation: "issue_refund", kind };
    const [control, treated] = (await execute(plan([fault], "perturb.dev/v3alpha1"), scenario)).results;
    assert.deepStrictEqual([control?.outcome, treated?.outcome, treated?.error], ["Passed", "Passed", undefined]);
    const held = kind === "late" ? [["complete", "issue_refund"], ["commit", "issue_refund"]] : [];
    assert.deepStrictEqual(
      treated?.events.map((e) => [e.kind, e.name]),
      [["call", "issue_refund"], ["inject", kind], ...held, ["call", "issue_refund"], ["commit", "issue_refund"]],
    );
    assert.deepStrictEqual(seen[0], [["string"], 1]);
    assert.deepStrictEqual(seen[1], [["TimeoutError", "string"], kind === "late" ? 2 : 1]);
  });
}

/**
 * A remote agent that cancels a task whose text is "cancel", asks for input on
 * one whose text is "ask", cancels a waiting task without a message, and
 * otherwise runs the refund tool as Delegate does.
 */
class Ends implements AgentExecutor {
  private readonly delegate: Delegate;

  constructor(tool: (args: JsonObject) => Promise<string>) {
    this.delegate = new Delegate(tool);
  }

  async execute(context: RequestContext, bus: ExecutionEventBus): Promise<void> {
    const { taskId, contextId } = context;
    const message = context.userMessage;
    const part = message.parts[0]?.content;
    const text = part?.$case === "text" ? part.value : "";
    if (text !== "cancel" && text !== "ask") {
      await this.delegate.execute(context, bus);
      return;
    }
    bus.publish(
      AgentEvent.task({
        id: taskId,
        contextId,
        status: { state: TaskState.TASK_STATE_SUBMITTED, message: undefined, timestamp: undefined },
        artifacts: [],
        history: [message],
        metadata: undefined,
      }),
    );
    const said = Message.fromJSON({ messageId: `${taskId}-status`, contextId, taskId, role: "ROLE_AGENT", parts: [{ text: "which order?" }] });
    const state = text === "cancel" ? TaskState.TASK_STATE_CANCELED : TaskState.TASK_STATE_INPUT_REQUIRED;
    bus.publish(AgentEvent.statusUpdate({ taskId, contextId, status: { state, message: said, timestamp: undefined }, metadata: undefined }));
    bus.finished();
  }

  async cancelTask(taskId: string, bus: ExecutionEventBus): Promise<void> {
    bus.publish(
      AgentEvent.statusUpdate({
        taskId,
        contextId: "",
        status: { state: TaskState.TASK_STATE_CANCELED, message: undefined, timestamp: undefined },
        metadata: undefined,
      }),
    );
    bus.finished();
  }
}

/** The state, the history with and without historyLength 0, and whether the status has a message, as GetTask reads them. */
async function look(client: Client, task: string): Promise<unknown[]> {
  const whole = await client.getTask(GetTaskRequest.fromJSON({ id: task }));
  const short = await client.getTask(GetTaskRequest.fromJSON({ id: task, historyLength: 0 }));
  return [
    taskStateToJSON(whole.status?.state ?? TaskState.TASK_STATE_UNSPECIFIED),
    whole.history.length,
    short.history.length,
    whole.status?.message !== undefined,
  ];
}

/** The class of the error that call raises, or null. */
async function raised(call: () => Promise<unknown>): Promise<string | null> {
  try {
    await call();
  } catch (error) {
    return (error as Error).constructor.name;
  }
  return null;
}

/** What a client reads about an ended task: GetTask, and what CancelTask and SubscribeToTask raise. */
async function ended(client: Client, task: string): Promise<unknown[]> {
  return [
    await look(client, task),
    await raised(() => client.cancelTask({ id: task } as Parameters<Client["cancelTask"]>[0])),
    await raised(async () => {
      for await (const _ of client.resubscribeTask({ id: task } as Parameters<Client["resubscribeTask"]>[0])) {
        // Drain the stream.
      }
    }),
  ];
}

/**
 * What a client reads about a waiting task, then cancels it. The SDK's own
 * subscription to a waiting task stays open, so only the fault's is read.
 */
async function waiting(client: Client, task: string, subscribe: boolean): Promise<unknown[]> {
  const first = await look(client, task);
  let events: string[] | null = null;
  if (subscribe) {
    events = [];
    for await (const event of client.resubscribeTask({ id: task } as Parameters<Client["resubscribeTask"]>[0])) {
      const payload = event.payload;
      events.push(payload?.$case === "task" ? taskStateToJSON(payload.value.status?.state ?? TaskState.TASK_STATE_UNSPECIFIED) : String(payload?.$case));
    }
  }
  const canceled = await client.cancelTask({ id: task } as Parameters<Client["cancelTask"]>[0]);
  return [
    first,
    events,
    [taskStateToJSON(canceled.status?.state ?? TaskState.TASK_STATE_UNSPECIFIED), canceled.history.length, canceled.status?.message !== undefined],
    await ended(client, task),
  ];
}

for (const kind of ["task_canceled", "task_input_required"]) {
  test(`the A2A SDK reads a task that ${kind} ended as the agent's own`, async () => {
    // Through wireFetch, the A2A JavaScript SDK's client reads a task that
    // task_canceled canceled, or that task_input_required left waiting for
    // input, also once the client cancels the waiting task, while the agent
    // knows the task as it is: completed.
    const ledger: string[] = [];
    const seen: Array<Record<string, unknown>> = [];
    const scenario = async (session: Session) => {
      ledger.length = 0;
      const tool = async (args: JsonObject): Promise<string> => {
        ledger.push(String(args["order_id"]));
        return "refunded";
      };
      const agent = endpointOf(new JsonRpcTransportHandler(new DefaultRequestHandler(CARD, new InMemoryTaskStore(), new Ends(tool))));
      const through = wireFetch(session, agent, { agents: { [AGENT_URL]: "issue_refund" }, commits: { issue_refund: () => ledger.length } });
      const client = await new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: through as typeof fetch })] }).createFromAgentCard(CARD);
      const direct = await new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: agent as typeof fetch })] }).createFromAgentCard(CARD);
      const task = await sendRefund(client, JSON.stringify({ order_id: "order-1", amount_cents: 3500 }));
      const asks = (await look(client, task))[0] === "TASK_STATE_INPUT_REQUIRED";
      seen.push({
        client: await (asks ? waiting(client, task, true) : ended(client, task)),
        agent: await ended(direct, task),
        own: await (kind === "task_input_required" ? waiting(direct, await sendRefund(direct, "ask"), false) : ended(direct, await sendRefund(direct, "cancel"))),
        refunds: ledger.length,
      });
      return { done: 1 };
    };
    const [control, treated] = (await execute(plan([{ operation: "issue_refund", kind }], "perturb.dev/v3alpha1"), scenario)).results;
    assert.deepStrictEqual(
      treated?.events.map((e) => e.kind),
      ["call", "inject", "commit"],
    );
    assert.deepStrictEqual(
      treated?.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
      ["applied"],
    );
    const errors = ["JsonRpcTaskNotCancelableError", "JsonRpcUnsupportedOperationError"];
    const completed = [["TASK_STATE_COMPLETED", 1, 0, false], ...errors];
    // The A2A Python SDK's server, whose answers the adapter gives, refuses to
    // cancel a canceled task; this SDK's server answers with the task. This
    // SDK's server also keeps the status message in the history.
    const [, treatment] = seen as [Record<string, unknown>, Record<string, unknown>];
    if (kind === "task_canceled") {
      // The agent's own canceled task, which the fault imitates.
      assert.deepStrictEqual(treatment["own"], [["TASK_STATE_CANCELED", 2, 0, true], null, errors[1]]);
      assert.deepStrictEqual(treatment["client"], [["TASK_STATE_CANCELED", 1, 0, true], ...errors]);
    } else {
      // The agent's own waiting task: GetTask, then CancelTask moves the status
      // message to the history and the task is canceled from then on. This
      // SDK's server holds the status message in the history before already.
      const own = [["TASK_STATE_INPUT_REQUIRED", 2, 0, true], null, ["TASK_STATE_CANCELED", 2, false]];
      assert.deepStrictEqual(treatment["own"], [...own, [["TASK_STATE_CANCELED", 2, 0, false], null, errors[1]]]);
      // The fault's subscription gets the task once and ends, where this SDK's
      // server keeps it open until the task changes.
      assert.deepStrictEqual(treatment["client"], [
        ["TASK_STATE_INPUT_REQUIRED", 1, 0, true],
        ["TASK_STATE_INPUT_REQUIRED"],
        own[2],
        [["TASK_STATE_CANCELED", 2, 0, false], ...errors],
      ]);
    }
    // The agent knows otherwise: the write ran and completed.
    assert.deepStrictEqual(treatment["agent"], completed);
    assert.equal(treatment["refunds"], 1);
    // Without a fault, the client and the agent agree.
    assert.deepStrictEqual((seen[0] as Record<string, unknown>)["client"], completed);
    assert.deepStrictEqual((seen[0] as Record<string, unknown>)["agent"], completed);
    assert.deepStrictEqual([control?.outcome, treated?.outcome], ["Passed", "Passed"]);
  });
}

test("an aborted message is neither sent nor answered by an injected failed task (#48)", async () => {
  const sent: unknown[] = [];
  const signal = AbortSignal.abort();
  const message = { jsonrpc: "2.0", id: 1, method: "SendMessage", params: { message: { messageId: "m-1" } } };
  const [, treated] = (
    await execute(plan([{ operation: "notify", kind: "task_failed" }], "perturb.dev/v3alpha1"), async (session) => {
      const send = wireFetch(
        session,
        async (input) => {
          sent.push(input);
          return Response.json({ jsonrpc: "2.0", id: 1, result: {} });
        },
        { agents: { "http://agents.test/notify": "notify" } },
      );
      await assert.rejects(
        send("http://agents.test/notify", { method: "POST", body: JSON.stringify(message), signal }),
        (e) => e === signal.reason,
      );
      return { done: 1 };
    })
  ).results;
  assert.deepStrictEqual(sent, []);
  assert.deepStrictEqual(treated?.events, []);
});