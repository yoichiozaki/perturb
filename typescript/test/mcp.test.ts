// The MCP adapter against the shared wire and tool-list vectors and the
// official MCP TypeScript SDK, as integrations/agents/test_adapters.py tests
// the Python WireTransport and AdapterTests.cs the .NET McpWireHandler.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { McpError } from "@modelcontextprotocol/sdk/types.js";

import { Experiment, Unchanged, ValidationError, run, type Run, type Scenario, type Session } from "../src/index.js";
import { INTERVENTIONS, operations, wireFetch, type Fetch, type Fixture } from "../src/mcp.js";
import type { JsonObject } from "../src/model.js";
import { ROOT, disconnected, rejection, received, receivedFields } from "./support.js";

type Row = Run["results"][number];

const BASE = "http://127.0.0.1";
const CUSTOM = new Set(Object.keys(INTERVENTIONS));

function conformance(name: string): JsonObject {
  return JSON.parse(readFileSync(join(ROOT, "conformance", name), "utf8")) as JsonObject;
}

const WIRE = conformance("mcp-wire.json");
const TOOLS = conformance("mcp-tools.json");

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

function execute(experiment: Experiment, scenario: Scenario, registered: Record<string, string>): Promise<Run> {
  return run(experiment, scenario, {
    target: "adapters",
    operations: registered as Record<string, "read" | "write" | "call">,
    interventions: INTERVENTIONS,
  });
}

function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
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
 * A body as Python's json.loads reads bytes, or null where it raises: UTF-16
 * after its byte order mark, otherwise UTF-8 without one, and no deeper than
 * CPython's default recursion limit lets its parser go. UTF-32 and UTF-16
 * without a byte order mark, which no case sends, are left out.
 */
function loads(bytes: Uint8Array): unknown {
  const encoding =
    bytes[0] === 0xff && bytes[1] === 0xfe ? "utf-16le" : bytes[0] === 0xfe && bytes[1] === 0xff ? "utf-16be" : "utf-8";
  try {
    const decoded = new TextDecoder(encoding, { fatal: true }).decode(bytes);
    return nesting(decoded) > 1000 ? null : (JSON.parse(decoded) as unknown);
  } catch {
    return null;
  }
}

async function bytesOf(init: RequestInit | undefined): Promise<Uint8Array> {
  const body = init?.body;
  return body === undefined || body === null ? new Uint8Array() : new Uint8Array(await new Response(body).arrayBuffer());
}

/**
 * The conformance file's server: every tools/call gets the 'served' result,
 * every other request an empty one, with the request's id, and each call of
 * issue_refund is counted in the ledger. sent records what it read, and heard
 * each message with the names of the fields it came with. A request whose
 * signal aborted fails as fetch fails it. With drop, the connection fails
 * before or after the server handles the request, as fetch fails. A case's
 * media, serves, stream and depth change the answer as the conformance file
 * says.
 */
function server(
  ledger: string[],
  sent: unknown[],
  drop: string | null = null,
  item: JsonObject = {},
  heard: Array<[unknown, Set<string>]> = [],
): Fetch {
  return async (input, init) => {
    if (init?.signal?.aborted === true) throw new DOMException("This operation was aborted", "AbortError");
    if (drop === "before") throw new TypeError("fetch failed");
    const message = loads(await bytesOf(init));
    sent.push(message);
    heard.push([message, received(input, init)]);
    const fields = isObject(message) ? message : {};
    let result: unknown = {};
    const calling = fields["method"] === "tools/call";
    if (calling) {
      const params = fields["params"];
      if (isObject(params) && params["name"] === "issue_refund") ledger.push("refunded");
      result = WIRE["served"];
    }
    if (drop !== null) throw new TypeError("fetch failed");
    if (calling && Object.hasOwn(item, "depth")) {
      let nested: unknown[] = [];
      for (let i = 0; i < (item["depth"] as number) - 3; i += 1) nested = [nested];
      result = { nested };
    }
    if (calling && Object.hasOwn(item, "media")) {
      return new Response("served", { status: 200, headers: { "content-type": item["media"] as string } });
    }
    const reply: JsonObject = { jsonrpc: "2.0", id: Object.hasOwn(fields, "id") ? fields["id"] : null };
    if (calling && item["serves"] === "error") reply["error"] = WIRE["refused"];
    else reply["result"] = result;
    if (item["stream"] === true) {
      // A notification, then the response, as a server streams them.
      const note = { jsonrpc: "2.0", method: "notifications/message", params: { level: "info", data: "working" } };
      const body =
        `event: message\ndata: ${JSON.stringify(note)}\n\n` + `event: message\nid: 1\ndata: ${JSON.stringify(reply)}\n\n`;
      return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
    }
    return Response.json(reply);
  };
}

interface Seen {
  status?: number;
  result?: unknown;
  rpcError?: unknown;
  notices?: number;
  error?: string;
  sent?: boolean;
  then?: Array<{ sent: boolean; status: number }>;
  refunds?: number;
  fields?: string[] | null;
}

function failure(error: unknown): string {
  if (error instanceof DOMException && error.name === "TimeoutError") return "timeout";
  return error instanceof TypeError ? "response_ended" : "infrastructure";
}

for (const item of WIRE["cases"] as JsonObject[]) {
  test(`wire vector: ${(item["about"] as string).slice(0, 72)}`, async () => {
    const ledger: string[] = [];
    const sent: unknown[] = [];
    const heard: Array<[unknown, Set<string>]> = [];
    const got: Seen[] = [];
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
              ? (_label, args) => args
              : null;
      const drop = (item["drop"] as string | undefined) ?? null;
      const send = wireFetch(session, server(ledger, sent, drop, item, heard), {
        commits: {
          issue_refund: () => {
            if (drop === "down" && ledger.length > 0) throw new Error("the ledger is down");
            return ledger.length;
          },
        },
        ...(fixture === null ? {} : { fixtures: { lookup_order: fixture } }),
      });
      const headers: Array<[string, string]> = [["content-type", "application/json"]];
      if (Object.hasOwn(item, "version")) headers.push(["mcp-protocol-version", item["version"] as string]);
      headers.push(...((item["headers"] ?? []) as Array<[string, string]>));
      const body = Object.hasOwn(item, "body")
        ? latin1(text(item["body"] as unknown[]))
        : new TextEncoder().encode(JSON.stringify(request));
      const seen: Seen = {};
      // As a client that gave up does: the request's signal aborts once its exchange ended.
      const exchange = new AbortController();
      try {
        const response = await send((item["url"] as string | undefined) ?? `${BASE}/mcp`, {
          method: "POST",
          body,
          headers,
          signal: exchange.signal,
        });
        seen.status = response.status;
        const media = response.headers.get("content-type") ?? "";
        let reply: JsonObject | null = null;
        if (response.status === 200 && media.startsWith("text/event-stream")) {
          const messages = (await response.text())
            .split("\n")
            .filter((line) => line.startsWith("data: "))
            .map((line) => JSON.parse(line.slice("data: ".length)) as JsonObject);
          seen.notices = messages.filter((m) => Object.hasOwn(m, "method")).length;
          reply = messages.find((m) => !Object.hasOwn(m, "method")) ?? null;
          assert.ok(reply !== null, "the stream holds no response");
        } else if (response.status === 200 && media.startsWith("application/json")) {
          reply = (await response.json().catch(() => null)) as JsonObject | null;
        }
        if (reply !== null) {
          assert.deepStrictEqual(reply["id"], request["id"]);
          if (Object.hasOwn(reply, "error")) seen.rpcError = reply["error"];
          else seen.result = reply["result"];
        }
      } catch (error) {
        // A client that swallows errors.
        seen.error = failure(error);
      }
      exchange.abort();
      seen.sent = sent.length > 0;
      seen.then = [];
      for (const step of (item["then"] ?? []) as JsonObject[]) {
        const before = sent.length;
        const later = step["request"];
        const response = await send(
          (step["url"] as string | undefined) ?? `${BASE}${(step["path"] as string | undefined) ?? "/mcp"}`,
          {
            method: (step["method"] as string | undefined) ?? "POST",
            ...(later === undefined ? {} : { body: JSON.stringify(later) }),
            headers: [
              ...(later === undefined ? [] : [["content-type", "application/json"] as [string, string]]),
              ...((step["headers"] ?? []) as Array<[string, string]>),
            ],
          },
        );
        seen.then.push({ sent: sent.length > before, status: response.status });
      }
      seen.refunds = ledger.length;
      if (Object.hasOwn(item, "fields")) seen.fields = receivedFields(item, heard);
      got.push(seen);
      return { done: 1 };
    };
    const faults = (item["faults"] ?? [item["fault"]]) as object[];
    // The last arm that ran: the treatment, or a control that failed closed.
    const version = (item["apiVersion"] as string | undefined) ?? "perturb.dev/v1";
    const result = await execute(plan(faults, version), scenario, WIRE["operations"] as Record<string, string>);
    const treated = result.results.at(-1) as Row;
    assert.equal(treated.outcome, item["outcome"], String(treated.error));
    const seen = got.at(-1) as Seen;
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
    assert.equal(seen.sent, item["sent"]);
    if (item["outcome"] === "Infrastructure Error") return;
    assert.equal(seen.status, item["status"]);
    assert.equal(seen.error, item["error"]);
    assert.deepStrictEqual(seen.result, item["result"]);
    assert.deepStrictEqual(seen.rpcError, item["rpcError"]);
    assert.equal(seen.notices, item["notices"]);
    assert.deepStrictEqual(
      seen.then,
      ((item["then"] ?? []) as JsonObject[]).map((s) => ({ sent: s["sent"], status: s["status"] })),
    );
    if (Object.hasOwn(item, "refunds")) assert.equal(seen.refunds, item["refunds"]);
    if (Object.hasOwn(item, "fields")) assert.deepStrictEqual(seen.fields, item["fields"]);
  });
}

test("operations derive capabilities from a server's tool list as the conformance file says", () => {
  for (const item of TOOLS["accepted"] as JsonObject[]) {
    const derived = operations(item["tools"], item["registered"] as Record<string, "read" | "write" | "call">);
    assert.deepStrictEqual(Object.entries(derived), Object.entries(item["operations"] as JsonObject), item["about"] as string);
  }
  for (const item of TOOLS["rejected"] as JsonObject[]) {
    assert.throws(
      () => operations(item["tools"], item["registered"] as Record<string, "read" | "write" | "call">),
      ValidationError,
      item["about"] as string,
    );
  }
});

test("operations explain what they refuse", () => {
  const refused = (tools: unknown, registered: Record<string, "read" | "write" | "call"> = {}): string => {
    try {
      operations(tools, registered);
    } catch (error) {
      assert.ok(error instanceof ValidationError);
      return error.message;
    }
    assert.fail("operations accepted the tools");
  };
  assert.equal(refused({ tools: [], nextCursor: "2" }), "A tools/list result with nextCursor is one page of several");
  assert.equal(
    refused([{ tools: [] }, { tools: [{ name: "a" }] }]),
    "Only the last page of a tools/list result has no nextCursor",
  );
  assert.equal(
    refused([{ tools: [], nextCursor: "2" }, { tools: [], nextCursor: "3" }]),
    "A tools/list result with nextCursor is one page of several",
  );
  // A list that mixes a tool and a page is a list of tools, so the page is no tool.
  assert.equal(
    refused([{ name: "a" }, { tools: [] }]),
    "MCP tool 2 needs a name that is an operation name: a letter, then up to 63 letters, digits, '_', '.' or '-'",
  );
  assert.equal(refused("lookup"), "Expected a tools/list result or a list of MCP tools");
  assert.equal(refused({ tools: { name: "lookup" } }), "Expected a tools/list result or a list of MCP tools");
  assert.equal(refused([{ name: "a", annotations: [] }]), "MCP tool 1 has annotations that are not an object");
  assert.equal(
    refused([{ name: "a" }, { name: "1b" }]),
    "MCP tool 2 needs a name that is an operation name: a letter, then up to 63 letters, digits, '_', '.' or '-'",
  );
  assert.equal(refused([{ name: "a", annotations: { readOnlyHint: "yes" } }]), "MCP tool 'a' has a readOnlyHint that is not a boolean");
  assert.equal(refused([{ name: "a" }, { name: "a" }]), "MCP tool 'a' is listed twice");
  assert.equal(
    refused([{ name: "a", annotations: { readOnlyHint: true } }], { a: "write" }),
    "'a' is registered as a write, but the server annotates it as a read",
  );
  // The registered operations come first, and a tool's own key is no inherited one.
  assert.deepStrictEqual(Object.keys(operations([{ name: "toString" }], { model: "call" })), ["model", "toString"]);
});

test("wireFetch needs a probe for every write and fixtures only for reads", async () => {
  const inner: Fetch = async () => Response.json({});
  const cases: Array<[Scenario, string]> = [
    [
      async (session) => {
        wireFetch(session, inner);
        return { done: 1 };
      },
      "Provide a commit probe for pay",
    ],
    [
      async (session) => {
        wireFetch(session, inner, { commits: { pay: () => 0 }, fixtures: { pay: (label) => label } });
        return { done: 1 };
      },
      "A fixture needs a read operation; 'pay' is a write",
    ],
    [
      async (session) => {
        wireFetch(session, inner, { commits: { pay: () => 0 }, fixtures: { other: (label) => label } });
        return { done: 1 };
      },
      "A fixture needs a read operation; 'other' is not registered",
    ],
  ];
  for (const [scenario, message] of cases) {
    const [row] = (await execute(plan([{ operation: "pay", kind: "fail" }]), scenario, { pay: "write" })).results;
    assert.equal(row?.outcome, "Infrastructure Error");
    assert.ok(String(row?.error).includes(message), String(row?.error));
  }
});

test("session_lost acts only on a tool call through a wireFetch", async () => {
  const scenario: Scenario = async (session) => {
    try {
      await session.call("pay", async () => "receipt");
    } catch {
      // A framework that swallows errors.
    }
    return { done: 1 };
  };
  const [, treated] = (await execute(plan([{ operation: "pay", kind: "session_lost" }]), scenario, { pay: "call" })).results;
  assert.equal(treated?.outcome, "Infrastructure Error");
  assert.ok(String(treated?.error).includes("must be a tool called through a wireFetch"), String(treated?.error));
});

const CALL = { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "pay", arguments: {} } };

for (const [faults, exposures, outcome] of [
  [[{ operation: "pay", kind: "session_lost" }], ["applied"], ["Passed", []]],
  // A later rule fails the call before the 404, so the lost session never
  // reaches the client.
  [
    [
      { operation: "pay", kind: "session_lost" },
      { operation: "pay", kind: "fail" },
    ],
    ["ineffective", "applied"],
    ["Not Exercised", ["unexposed-1"]],
  ],
] as const) {
  test(`a lost session records whether the client saw it: ${faults.length} rule(s)`, async () => {
    const statuses: number[] = [];
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, async (_input, init) => {
        const message = JSON.parse(new TextDecoder().decode(await bytesOf(init))) as JsonObject;
        return Response.json({ jsonrpc: "2.0", id: message["id"], result: {} });
      });
      statuses.push((await send(`${BASE}/mcp`, { method: "POST", body: JSON.stringify(CALL) })).status);
      return { done: 1 };
    };
    const [, treated] = (await execute(plan(faults, "perturb.dev/v3alpha1"), scenario, { pay: "call" })).results;
    assert.deepStrictEqual(
      treated?.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
      exposures,
    );
    assert.equal(statuses.at(-1), faults.length === 1 ? 404 : 500);
    assert.deepStrictEqual([treated?.outcome, treated?.issues], outcome);
  });
}

test("a caller's abort after session_lost leaves the effect unknown", async () => {
  const [, treated] = (
    await execute(plan([{ operation: "pay", kind: "session_lost" }], "perturb.dev/v3alpha1"), async (session) => {
      const hang: Fetch = (_input, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
        });
      const send = wireFetch(session, hang);
      await assert.rejects(
        send(`${BASE}/mcp`, { method: "POST", body: JSON.stringify(CALL), signal: AbortSignal.timeout(50) }),
        (error: Error) => error.name === "TimeoutError",
      );
      return { done: 1 };
    }, { pay: "call" })
  ).results;
  assert.deepStrictEqual(
    treated?.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
    ["unknown"],
  );
});

test("a lost session answers later requests unread and lets earlier ones finish", async () => {
  // A request in the lost session that would fail closed if it were read is
  // answered 404 all the same, and a request that the adapter admitted
  // before the loss, such as an event stream, still finishes.
  const seen: unknown[] = [];
  const later = [[CALL], { ...CALL, params: { name: "unregistered" } }, latin1('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{"note":"\\ud800"}}}')];
  const scenario: Scenario = async (session) => {
    let opened!: () => void;
    let release!: () => void;
    const ready = new Promise<void>((resolve) => (opened = resolve));
    const held = new Promise<void>((resolve) => (release = resolve));
    const send = wireFetch(session, async (_input, init) => {
      if (init?.method === "GET") {
        opened();
        await held;
      }
      return Response.json({ jsonrpc: "2.0", id: 1, result: {} });
    });
    const named = { "mcp-session-id": "s-1" };
    const url = `${BASE}/mcp`;
    const stream = send(url, { method: "GET", headers: named });
    await ready;
    const lost = await send(url, { method: "POST", body: JSON.stringify(CALL), headers: named });
    if (session.treatment) {
      for (const body of later) {
        const payload = body instanceof Uint8Array ? body : JSON.stringify(body);
        const response = await send(url, { method: "POST", body: payload, headers: { ...named, "content-type": "application/json" } });
        seen.push(response.status);
      }
    }
    release();
    seen.push([(await stream).status, lost.status]);
    return { done: 1 };
  };
  const [, treated] = (await execute(plan([{ operation: "pay", kind: "session_lost" }], "perturb.dev/v3alpha1"), scenario, { pay: "call" })).results;
  assert.deepStrictEqual([treated?.outcome, treated?.error], ["Passed", undefined]);
  assert.deepStrictEqual(
    treated?.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
    ["applied"],
  );
  assert.deepStrictEqual(seen.slice(-4), [404, 404, 404, [200, 404]]);
});

test("a lost session on a host of many digits stays lost", async () => {
  // A host of more digits than CPython converts is a name, as in .NET, whose
  // Uri cannot even hold it.
  const url = `http://${"1".repeat(4400)}/mcp`;
  const seen: number[] = [];
  const scenario: Scenario = async (session) => {
    const send = wireFetch(session, async () => Response.json({ jsonrpc: "2.0", id: 1, result: {} }));
    for (let i = 0; i < 2; i += 1) {
      seen.push((await send(url, { method: "POST", body: JSON.stringify(CALL), headers: { "mcp-session-id": "s-1" } })).status);
    }
    return { done: 1 };
  };
  const results = (await execute(plan([{ operation: "pay", kind: "session_lost" }], "perturb.dev/v3alpha1"), scenario, { pay: "call" })).results;
  assert.deepStrictEqual(
    results.map((r) => [r.outcome, r.error]),
    [
      ["Passed", undefined],
      ["Passed", undefined],
    ],
  );
  assert.deepStrictEqual(seen.slice(-2), [404, 404]);
});

test("a session belongs to its endpoint, read from the URL as the caller wrote it", async () => {
  // Pairs of the URL a session was lost at and a later URL with the same id:
  // whether they are one endpoint. A URL object reaches the fetch as its href.
  const table: Array<[string, string | URL, boolean]> = [
    ["http://[::ffff:1.2.3.4]/mcp", "http://[::ffff:102:304]/mcp", true],
    ["http://[::ffff:1.2.3.4]/mcp", new URL("http://[::ffff:1.2.3.4]/mcp"), true],
    ["http://[1:0:0:1:0:0:0:1]/mcp", "http://[1:0:0:1::1]/mcp", true],
    ["http://[1:0:0:1:0:0:0:1]/mcp", "http://[1::1:0:0:1]/mcp", false],
    ["http://[0:0:1:0:0:1:0:0]/mcp", "http://[::1:0:0:1:0:0]/mcp", true],
    ["http://[1:0:0:0:0:0:0:0]/mcp", "http://[1::]/mcp", true],
    ["http://[::]/mcp", "http://[0:0:0:0:0:0:0:0]/mcp", true],
    ["http://[::1.2.3.4]/mcp", "http://[::102:304]/mcp", true],
    ["http://[A::B]/mcp", "http://[a::b]/mcp", true],
    ["http://127.0.0.1/mcp", "http://2130706433/mcp", true],
    ["http://127.0.0.1/mcp", "http://0177.0.0.1/mcp", true],
    ["http://127.0.0.1/mcp", "http://0X7F.1/mcp", true],
    ["http://127.0.0.1/mcp", "http://127.0.1/mcp", true],
    ["http://0.0.0.1/mcp", "http://256.0.0.1/mcp", false],
    ["http://1.2.4.0/mcp", "http://1.2.3.256/mcp", false],
    ["http://255.255.255.255/mcp", "http://4294967295/mcp", true],
    ["http://127.0.0.1/mcp", "http://127.0.0.1.:80/mcp", false],
    ["http://127.0.0.1/mcp", new URL("http://127.1/mcp"), true],
    ["http://127.0.0.1/mcp", "http://127.0.0.1:080/mcp", true],
    ["http://127.0.0.1/mcp", "http://127.0.0.1:/mcp", true],
    ["https://127.0.0.1/mcp", "https://127.0.0.1:443/mcp", true],
    ["http://127.0.0.1/mcp", "HTTP://user:pw@127.0.0.1/mcp#x", true],
    ["http://127.0.0.1/mcp", "  \t http://127.0.0.1/m\ncp", true],
    ["http://127.0.0.1/mcp", "http://127.0.0.1/a/./b/../../mcp/", true],
    ["http://127.0.0.1/mcp", "http://127.0.0.1/mcp%2f", false],
    ["http://127.0.0.1/m%7Ecp", "http://127.0.0.1/m~cp", true],
    ["http://127.0.0.1/%zz", "http://127.0.0.1/%25zz", true],
    ["http://127.0.0.1/é", "http://127.0.0.1/%C3%A9", true],
    ["http://Example.COM/mcp", "http://example.com/mcp", true],
    ["http://A%B/mcp", "http://a%B/mcp", true],
    ["http://A%B/mcp", "http://a%b/mcp", false],
    ["http://ÉXAMPLE.com/mcp", "http://xn--xample-9ua.com/mcp", true],
    ["http://[v1.Ab]/mcp", "http://[v1.ab]/mcp", true],
  ];
  for (const [first, then, same] of table) {
    const statuses: number[] = [];
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, async () => Response.json({ jsonrpc: "2.0", id: 1, result: {} }));
      const named = { "mcp-session-id": "s-1" };
      statuses.push((await send(first, { method: "POST", body: JSON.stringify(CALL), headers: named })).status);
      statuses.push((await send(then, { method: "GET", headers: named })).status);
      return { done: 1 };
    };
    await execute(plan([{ operation: "pay", kind: "session_lost" }]), scenario, { pay: "call" });
    assert.deepStrictEqual(statuses.slice(-2), [404, same ? 404 : 200], `${first} then ${String(then)}`);
  }
});

test("a URL that Python's urlsplit refuses names no endpoint", async () => {
  // Nothing stays lost, as in Python, where the client's URL library would
  // have refused it before the transport.
  for (const url of [
    "http://[::1/mcp",
    "http://::1]/mcp",
    "http://a[::1]/mcp",
    "http://[::1]x/mcp",
    "http://[1.2.3.4]/mcp",
    "http://[v1]/mcp",
    "http://[::1%]/mcp",
    "http://[::1%%1]/mcp",
    "http://u[x]@host/mcp",
    "http://ex\u2100ample.com/mcp",
    "http://us\uff1aer@127.0.0.1/mcp",
    "http://127.0.0.1:65536/mcp",
    "http://127.0.0.1:8x/mcp",
    "http:///mcp",
    "ftp://127.0.0.1/mcp",
    "//127.0.0.1/mcp",
    "http://[1:2:3:4:5:6:7:8:9]/mcp",
    "http://[1::2::3]/mcp",
    "http://[1:2:3:4:5:6:7::8]/mcp",
    "http://[:1:2:3:4:5:6:7]/mcp",
    "http://[1:2:3:4:5:6:7:]/mcp",
    "http://[12345::]/mcp",
    "http://[::1.2.3]/mcp",
    "http://[::01.2.3.4]/mcp",
    "http://[1:2]/mcp",
  ]) {
    const statuses: number[] = [];
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, async () => Response.json({ jsonrpc: "2.0", id: 1, result: {} }));
      const named = { "mcp-session-id": "s-1" };
      statuses.push((await send(url, { method: "POST", body: JSON.stringify(CALL), headers: named })).status);
      statuses.push((await send(url, { method: "GET", headers: named })).status);
      return { done: 1 };
    };
    await execute(plan([{ operation: "pay", kind: "session_lost" }]), scenario, { pay: "call" });
    assert.deepStrictEqual(statuses.slice(-2), [404, 200], url);
  }
});

test("a tool call is read from a Request and from a streamed body, and still sent whole", async () => {
  const bodies: string[] = [];
  const scenario: Scenario = async (session) => {
    bodies.length = 0;
    const send = wireFetch(session, async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      bodies.push(await request.text());
      return Response.json({ jsonrpc: "2.0", id: 1, result: { content: [] } });
    });
    const text = JSON.stringify(CALL);
    await send(new Request(`${BASE}/mcp`, { method: "POST", body: text }));
    const stream = new Blob([text]).stream();
    await send(`${BASE}/mcp`, { method: "post", body: stream, duplex: "half" } as RequestInit);
    await send(`${BASE}/mcp`, { method: "POST", body: new Blob([text]) });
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
  assert.deepStrictEqual(bodies, Array(3).fill(JSON.stringify(CALL)));
});

test("a write's response is read whole before its commit probe runs", async () => {
  // The server commits once it has written the whole body, as a server that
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
      { commits: { pay: () => paid } },
    );
    const response = await send(`${BASE}/mcp`, { method: "POST", body: JSON.stringify(CALL) });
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

test("a lost response fails as fetch fails when the server closes the connection", async () => {
  const seen: unknown[] = [];
  await execute(
    plan([{ operation: "pay", kind: "response_loss" }]),
    async (session) => {
      let paid = 0;
      const answer: Fetch = async () => {
        paid += 1;
        return new Response('{"jsonrpc":"2.0","id":1,"result":{}}', { headers: { "content-type": "application/json" } });
      };
      const send = wireFetch(session, answer, { commits: { pay: () => paid } });
      await send(`${BASE}/mcp`, { method: "POST", body: JSON.stringify(CALL) }).catch((error: unknown) => seen.push(error));
      return { done: 1 };
    },
    { pay: "write" },
  );
  assert.equal(seen.length, 1);
  assert.deepEqual(rejection(seen[0]), rejection(await disconnected("before")));
});

test("a write that its server answers without a change records no commit", async () => {
  const scenario: Scenario = async (session) => {
    const send = wireFetch(
      session,
      async () => Response.json({ jsonrpc: "2.0", id: 1, result: { content: [], isError: true } }),
      { commits: { pay: () => ({ paid: 0 }) } },
    );
    await send(`${BASE}/mcp`, { method: "POST", body: JSON.stringify(CALL) });
    return { done: 1 };
  };
  const [control] = (await execute(plan([{ operation: "pay", kind: "fail", start: 2 }]), scenario, { pay: "write" })).results;
  assert.deepStrictEqual(
    [control?.outcome, control?.events.map((e) => [e.kind, e.name])],
    ["Passed", [["call", "pay"]]],
  );
});

test("a tool call's answer without a body passes as it is", async () => {
  for (const status of [204, 205, 304]) {
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, async () => new Response(null, { status, statusText: "Done" }));
      const response = await send(`${BASE}/mcp`, { method: "POST", body: JSON.stringify(CALL) });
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
    [true, null, "é\n\u2028\"\\\x7f", 10n ** 20n, { a: [1, { b: false }], "": "x" }],
    undefined,
  ];
  const scenario: Scenario = async (session) => {
    if (!session.treatment) return { done: 1 };
    let n = 0;
    const send = wireFetch(session, async () => Response.json({}), {
      fixtures: { lookup: () => answers[n++] },
    });
    const id = "1".repeat(30);
    for (let i = 0; i < answers.length; i += 1) {
      const response = await send(`${BASE}/mcp`, {
        method: "POST",
        body: `{"jsonrpc":"2.0","id":${id},"method":"tools/call","params":{"name":"lookup"}}`,
      });
      const raw = await response.text();
      assert.ok(raw.includes(`"id":${id}`), raw);
      texts.push(((JSON.parse(raw) as { result: { content: Array<{ text: string }> } }).result.content[0] as { text: string }).text);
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

test("replace answers a fixture's object, and a bigint in it, as the tool result itself", async () => {
  let reply: unknown = null;
  const scenario: Scenario = async (session) => {
    if (!session.treatment) return { done: 1 };
    const send = wireFetch(session, async () => Response.json({}), {
      fixtures: { lookup: (_label, args) => ({ structuredContent: { big: 2n ** 64n, args }, resultType: "partial" }) },
    });
    const response = await send(`${BASE}/mcp`, {
      method: "POST",
      headers: { "mcp-protocol-version": "2026-07-28" },
      body: '{"jsonrpc":"2.0","id":"r","method":"tools/call","params":{"name":"lookup","arguments":{"n":18446744073709551616,"m":1.5}}}',
    });
    reply = await response.text();
    return { done: 1 };
  };
  await execute(plan([{ operation: "lookup", kind: "replace", value: "x" }]), scenario, { lookup: "read" });
  assert.equal(
    reply,
    '{"jsonrpc":"2.0","id":"r","result":{"structuredContent":{"big":18446744073709551616,"args":{"n":18446744073709551616,"m":1.5}},"resultType":"partial"}}',
  );
});

test("a body is read as Python's json.loads reads its bytes with surrogateescape", async () => {
  // Each body against what Python's adapter does with it: observes the call,
  // refuses it because it could not write it back, or passes it unobserved as
  // no tool call.
  const encoder = new TextEncoder();
  const call = encoder.encode(JSON.stringify(CALL));
  const within = (...pieces: Array<number | string>): Uint8Array =>
    Uint8Array.from([
      ...encoder.encode('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{"n":"'),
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
    [Uint8Array.from([...call, ...encoder.encode(" \r\n\t")]), "observed"],
    [Uint8Array.from([...call, ...encoder.encode(" x")]), "unobserved"],
    [Uint8Array.from([0x0c, ...call]), "unobserved"],
    [within(0x01), "unobserved"],
  ];
  const got: string[] = [];
  for (const [body] of table) {
    const scenario: Scenario = async (session) => {
      const send = wireFetch(session, async () => Response.json({ jsonrpc: "2.0", id: 1, result: {} }));
      await send(`${BASE}/mcp`, { method: "POST", body }).catch(() => null);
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

/**
 * The refunds server of the official SDK, one per session: issue_refund
 * writes to the ledger, refund_status only reads. A request in no session
 * starts one; one in a session that the server does not know gets 404. It
 * offers no event stream on GET. A request whose signal aborted fails as fetch
 * fails it.
 */
function refunds(ledger: string[], log: Array<[string, unknown]>): Fetch {
  const sessions = new Map<string, WebStandardStreamableHTTPServerTransport>();
  return async (input, init) => {
    if (init?.signal?.aborted === true) throw new DOMException("This operation was aborted", "AbortError");
    const request = new Request(input, init);
    const body = request.method === "POST" ? ((await request.clone().json()) as JsonObject) : {};
    log.push([request.method, body["method"] ?? null]);
    if (request.method === "GET") return new Response(null, { status: 405 });
    const id = request.headers.get("mcp-session-id");
    let transport = id === null ? undefined : sessions.get(id);
    if (id !== null && transport === undefined) return new Response(null, { status: 404 });
    if (transport === undefined) {
      const created = new WebStandardStreamableHTTPServerTransport({
        sessionIdGenerator: () => crypto.randomUUID(),
        onsessioninitialized: (sid) => void sessions.set(sid, created),
        onsessionclosed: (sid) => void sessions.delete(sid),
      });
      const mcp = new McpServer({ name: "refunds", version: "1.0.0" });
      mcp.registerTool("issue_refund", { annotations: { readOnlyHint: false } }, async () => {
        ledger.push("order-1");
        return { content: [{ type: "text", text: `rf-${ledger.length}` }] };
      });
      mcp.registerTool("refund_status", { annotations: { readOnlyHint: true } }, async () => ({
        content: [{ type: "text", text: "refunded" }],
      }));
      await mcp.connect(created);
      transport = created;
    }
    return transport.handleRequest(request);
  };
}

test("a client of the official MCP SDK cannot run a write twice after session_lost", async () => {
  // The exit test of ROADMAP's TypeScript slice 5: the SDK's own client keeps
  // the id of a session that it was told is lost. Its next call in that
  // session fails without reaching the server, so a write runs once, and a
  // new session works.
  const seen = new Map<boolean, [unknown[], number, Array<[string, unknown]>]>();
  const refund = { order_id: "order-1", amount_cents: 3500 };
  const scenario: Scenario = async (session: Session) => {
    const ledger: string[] = [];
    const log: Array<[string, unknown]> = [];
    const results: unknown[] = [];
    const send = wireFetch(session, refunds(ledger, log), { commits: { issue_refund: () => ledger.length } });
    for (const calls of [
      [
        ["issue_refund", refund],
        ["issue_refund", refund],
      ],
      [["refund_status", { order_id: "order-1" }]],
    ] as const) {
      const transport = new StreamableHTTPClientTransport(new URL(`${BASE}/mcp`), { fetch: send });
      const client = new Client({ name: "perturb", version: "1.0.0" });
      await client.connect(transport);
      for (const [name, args] of calls) {
        try {
          const result = await client.callTool({ name, arguments: args });
          results.push((result.content as Array<{ text: string }>)[0]?.text);
        } catch (error) {
          results.push((error as { code?: unknown }).code);
        }
      }
      await transport.terminateSession().catch((error: { code?: unknown }) => results.push(["closed", error.code]));
      await client.close();
    }
    seen.set(session.treatment, [results, ledger.length, log]);
    return { done: 1 };
  };
  const [, treated] = (
    await execute(plan([{ operation: "issue_refund", kind: "session_lost" }], "perturb.dev/v3alpha1"), scenario, {
      issue_refund: "write",
      refund_status: "read",
    })
  ).results;
  assert.deepStrictEqual([treated?.outcome, treated?.error], ["Passed", undefined]);
  assert.deepStrictEqual(
    treated?.events.filter((e) => e.kind !== "mark").map((e) => [e.kind, e.name, e.exposure ?? null]),
    [
      ["call", "issue_refund", null],
      ["inject", "session_lost", "applied"],
      ["commit", "issue_refund", null],
      ["call", "refund_status", null],
    ],
  );
  assert.deepStrictEqual(seen.get(false)?.slice(0, 2), [["rf-1", "rf-2", "refunded"], 2]);
  assert.deepStrictEqual(seen.get(true)?.slice(0, 2), [[404, 404, ["closed", 404], "refunded"], 1]);
  const log = seen.get(true)?.[2] ?? [];
  // The second refund and the closing DELETE of the lost session never reach
  // the server.
  assert.equal(log.filter(([, method]) => method === "tools/call").length, 2);
  assert.equal(log.filter(([method]) => method === "DELETE").length, 1);
});

test("an rpc_error reaches a client of the official MCP SDK after the write commits", async () => {
  // The server streams each answer, so the adapter swaps the response event
  // of the stream: the refund runs once, the client rejects with the injected
  // JSON-RPC error in place of its result, and the session goes on.
  const seen = new Map<boolean, [unknown[], number]>();
  const media: Array<string | null> = [];
  const scenario: Scenario = async (session: Session) => {
    const ledger: string[] = [];
    const results: unknown[] = [];
    media.length = 0;
    const send = wireFetch(session, refunds(ledger, []), { commits: { issue_refund: () => ledger.length } });
    const traced: Fetch = async (input, init) => {
      const response = await send(input, init);
      media.push(response.headers.get("content-type"));
      return response;
    };
    const transport = new StreamableHTTPClientTransport(new URL(`${BASE}/mcp`), { fetch: traced });
    const client = new Client({ name: "perturb", version: "1.0.0" });
    await client.connect(transport);
    for (const [name, args] of [
      ["issue_refund", { order_id: "order-1", amount_cents: 3500 }],
      ["refund_status", { order_id: "order-1" }],
    ] as const) {
      try {
        const result = await client.callTool({ name, arguments: args });
        results.push((result.content as Array<{ text: string }>)[0]?.text);
      } catch (error) {
        assert.ok(error instanceof McpError, String(error));
        results.push([error.code, error.message]);
      }
    }
    await transport.terminateSession();
    await client.close();
    seen.set(session.treatment, [results, ledger.length]);
    return { done: 1 };
  };
  const [, treated] = (
    await execute(plan([{ operation: "issue_refund", kind: "rpc_error" }], "perturb.dev/v3alpha1"), scenario, {
      issue_refund: "write",
      refund_status: "read",
    })
  ).results;
  assert.deepStrictEqual([treated?.outcome, treated?.error], ["Passed", undefined]);
  assert.deepStrictEqual(
    treated?.events.filter((e) => e.kind !== "mark").map((e) => [e.kind, e.name, e.exposure ?? null]),
    [
      ["call", "issue_refund", null],
      ["inject", "rpc_error", "applied"],
      ["commit", "issue_refund", null],
      ["call", "refund_status", null],
    ],
  );
  const erred = [-32603, "MCP error -32603: Perturb injected rpc_error: the server failed after the tool ran"];
  assert.deepStrictEqual(seen.get(false), [["rf-1", "refunded"], 1]);
  assert.deepStrictEqual(seen.get(true), [[erred, "refunded"], 1]);
  // Initialize, its notification, the refused GET of an event stream, the two
  // calls and the closing DELETE: the calls' answers are streams.
  assert.deepStrictEqual(media.slice(3, 5), ["text/event-stream", "text/event-stream"], String(media));
});

for (const kind of ["late", "settled", "timeout"]) {
  const title =
    kind === "late"
      ? "late ends reaches the official MCP SDK's server after its client gave up"
      : kind === "settled"
        ? "late ends reaches the official MCP SDK's server in settle(), after its client closed"
        : "timeout ends never reaches the official MCP SDK's server";
  test(`a refund that ${title} (#105)`, async () => {
    // The agent that refunds again after a failed refund, once it has read the
    // status. late holds the first refund until just before the retry and then
    // sends it in the session that the SDK's client opened, so the server
    // refunds twice. Held for longer, it goes in settle(), after the client
    // closed and aborted the signal of every request it made. timeout, the
    // negative control, never sends it.
    const seen = new Map<boolean, [unknown[], number]>();
    const refund = { order_id: "order-1", amount_cents: 3500 };
    const scenario: Scenario = async (session: Session) => {
      const ledger: string[] = [];
      const results: unknown[] = [];
      const send = wireFetch(session, refunds(ledger, []), { commits: { issue_refund: () => ledger.length } });
      const transport = new StreamableHTTPClientTransport(new URL(`${BASE}/mcp`), { fetch: send });
      const client = new Client({ name: "perturb", version: "1.0.0" });
      await client.connect(transport);
      const call = async (name: string, args: object): Promise<unknown> =>
        ((await client.callTool({ name, arguments: args as Record<string, unknown> })).content as Array<{ text: string }>)[0]?.text;
      try {
        results.push(await call("issue_refund", refund));
      } catch (error) {
        results.push((error as Error).name);
        results.push(await call("refund_status", { order_id: "order-1" }));
        results.push(await call("issue_refund", refund));
      }
      await client.close();
      await session.settle();
      seen.set(session.treatment, [results, ledger.length]);
      return { done: 1 };
    };
    const fault =
      kind === "timeout"
        ? { operation: "issue_refund", kind }
        : { operation: "issue_refund", kind: "late", calls: kind === "late" ? 2 : 9 };
    const [, treated] = (
      await execute(plan([fault], "perturb.dev/v3alpha1"), scenario, { issue_refund: "write", refund_status: "read" })
    ).results;
    assert.deepStrictEqual([treated?.outcome, treated?.error], ["Passed", undefined]);
    const held = [
      ["complete", "issue_refund", null],
      ["commit", "issue_refund", null],
    ];
    const retry = [
      ["call", "issue_refund", null],
      ["commit", "issue_refund", null],
    ];
    assert.deepStrictEqual(
      treated?.events.filter((e) => e.kind !== "mark").map((e) => [e.kind, e.name, e.exposure ?? null]),
      [
        ["call", "issue_refund", null],
        ["inject", fault.kind, "applied"],
        ["call", "refund_status", null],
        ...(kind === "late" ? [...held, ...retry] : kind === "settled" ? [...retry, ...held] : retry),
      ],
    );
    assert.deepStrictEqual(seen.get(false), [["rf-1"], 1]);
    assert.deepStrictEqual(seen.get(true), [
      ["TimeoutError", "refunded", kind === "late" ? "rf-2" : "rf-1"],
      kind === "timeout" ? 1 : 2,
    ]);
  });
}

test("an aborted request is neither sent nor answered by an injected replacement (#48)", async () => {
  const sent: unknown[] = [];
  const signal = AbortSignal.abort();
  const lookup = { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "lookup", arguments: {} } };
  const [, treated] = (
    await run(
      plan([{ operation: "lookup", kind: "replace", value: "cached" }], "perturb.dev/v3alpha1"),
      async (session) => {
        const send = wireFetch(session, async (input) => {
          sent.push(input);
          return Response.json({ jsonrpc: "2.0", id: 1, result: {} });
        });
        await assert.rejects(
          send("http://tools.test/mcp", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify(lookup),
            signal,
          }),
          (e) => e === signal.reason,
        );
        return { done: 1 };
      },
      { target: "adapters", operations: { lookup: "read" } },
    )
  ).results;
  assert.deepStrictEqual(sent, []);
  assert.deepStrictEqual(treated?.events, []);
});