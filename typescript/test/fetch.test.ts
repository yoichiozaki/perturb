// The fetch adapter against the shared rewrite vectors and the OpenAI SDK for
// Node.js, as integrations/agents/test_adapters.py tests the Python transport
// and AdapterTests.cs the .NET handler.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import OpenAI from "openai";

import {
  Experiment,
  ExperimentStopped,
  Fact,
  Fault,
  Receipt,
  Tape,
  ValidationError,
  attach,
  decode as strict,
  explore,
  phaseOf,
  readDocument,
  run,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import {
  INTERVENTIONS,
  PROPOSAL_INTERVENTIONS,
  ProposalSwap,
  faultFetch,
  wireModel,
  type FaultFetchOptions,
  type Fetch,
  type ProposalFixture,
  type WireModelOptions,
} from "../src/fetch.js";
import type { JsonObject } from "../src/model.js";
import { pythonJson } from "../src/report.js";
import { wireTools } from "../src/tools.js";
import {
  attempt,
  control,
  langchain,
  made,
  ownLoop,
  stock,
  toolbox,
  vercel,
  type Api,
  type Loop,
  type Stock,
  type Tools,
} from "./stock.js";
import { ROOT, disconnected, rejection } from "./support.js";

const STREAM = "text/event-stream";
const CUSTOM = new Set(Object.keys(INTERVENTIONS));

// The SDK waits 0.5 s and more before it retries a timed-out request. The
// suite skips the wait, not the retry: the SDK still decides whether and how
// often to retry, and an injected status already says retry-after-ms: 1.
const SDK_BACKOFF = (OpenAI.prototype as unknown as { calculateDefaultRetryTimeoutMillis: unknown })
  .calculateDefaultRetryTimeoutMillis;
(OpenAI.prototype as unknown as { calculateDefaultRetryTimeoutMillis: () => number }).calculateDefaultRetryTimeoutMillis =
  () => 0;

function conformance(name: string): JsonObject {
  return JSON.parse(readFileSync(join(ROOT, "conformance", name), "utf8")) as JsonObject;
}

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

function execute(experiment: Experiment, scenario: Scenario): Promise<Run> {
  return run(experiment, scenario, { target: "adapters", operations: { model: "call" }, interventions: INTERVENTIONS });
}

function arm(session: Session): string {
  return session.treatment ? "treatment" : "control";
}

function rows(result: Run): [Run["results"][number], Run["results"][number]] {
  const [control, treated] = result.results;
  assert.ok(control !== undefined && treated !== undefined);
  return [control, treated];
}

/** A body as the fixture writes it: events, JSON or text. */
function encode(media: string, body: unknown): string {
  if (media === STREAM) {
    return (body as JsonObject[])
      .map(
        (event) =>
          Object.entries(event)
            .map(([field, value]) => `${field}: ${typeof value === "string" ? value : JSON.stringify(value)}\n`)
            .join("") + "\n",
      )
      .join("");
  }
  return typeof body === "string" ? body : JSON.stringify(body);
}

/** A body as the fixture reads it: events, JSON or text. */
function decode(media: string, content: string, read: (text: string) => unknown = JSON.parse): unknown {
  if (media === "application/json") return read(content);
  if (media !== STREAM) return content;
  return content
    .replace(/\r\n/g, "\n")
    .split("\n\n")
    .filter((block) => block.trim() !== "")
    .map((block) => {
      const event: JsonObject = {};
      const data: string[] = [];
      for (const line of block.split("\n")) {
        const at = line.indexOf(":");
        const field = at === -1 ? line : line.slice(0, at);
        const value = at === -1 ? "" : line.slice(at + 1).replace(/^ /, "");
        if (field === "data") data.push(value);
        else event[field] = value;
      }
      const joined = data.join("\n");
      try {
        event["data"] = read(joined);
      } catch {
        event["data"] = joined;
      }
      return event;
    });
}

function served(item: JsonObject): Fetch {
  return async () =>
    new Response(encode(item["type"] as string, item["body"]), {
      status: (item["status"] as number | undefined) ?? 200,
      headers: { "content-type": item["type"] as string },
    });
}

const REWRITES = [
  "truncate.json",
  "content-filter.json",
  "malformed-arguments.json",
  "unknown-tool.json",
  "wrong-type-arguments.json",
  "repeated-call.json",
  "refusal.json",
  "stream-error.json",
].map(conformance);

for (const file of REWRITES) {
  for (const item of file["cases"] as JsonObject[]) {
    test(`${file["kind"] as string} changes ${item["name"] as string} as the conformance file says`, async () => {
      const seen = new Map<string, [number, unknown]>();
      const received = new Map<string, string[]>();
      const then = (item["then"] as JsonObject[] | undefined) ?? [];
      const scenario: Scenario = async (session) => {
        const bodies: string[] = [];
        received.set(arm(session), bodies);
        const answer = served(item);
        const handler: Fetch = async (input, init) => {
          bodies.push(await new Request(input, init).text());
          return answer(input, init);
        };
        const send = faultFetch(session, handler);
        const url = `https://offline.invalid${item["path"] as string}`;
        let response: Response;
        try {
          response = await send(url, {
            method: "POST",
            body: "{}",
            headers: { "content-type": "application/json" },
          });
        } catch {
          // A framework may swallow the defect; the arm still ends as Infrastructure Error.
          return { done: 1 };
        }
        for (const step of then) {
          const body = step["request"];
          await send(url, {
            method: "POST",
            body: typeof body === "string" ? body : JSON.stringify(body),
            headers: { "content-type": "application/json" },
          });
        }
        seen.set(arm(session), [response.status, decode(item["type"] as string, await response.text())]);
        return { done: 1 };
      };
      // Later requests of the arm are sent unfaulted, to see what the server gets.
      const faults = [{ operation: "model", kind: file["kind"], invocation: 1 }];
      const status = (item["status"] as number | undefined) ?? 200;
      // A string body is the text sent, compared after parsing it alike.
      const expected = (value: unknown): unknown => decode(item["type"] as string, encode(item["type"] as string, value));
      const [control, treated] = rows(await execute(plan(faults), scenario));
      assert.deepStrictEqual([control.outcome, seen.get("control")], ["Passed", [status, expected(item["body"])]]);
      if (item["rewritten"] === null) {
        assert.equal(treated.outcome, "Infrastructure Error");
      } else {
        assert.deepStrictEqual(
          [treated.outcome, seen.get("treatment")],
          ["Passed", [status, expected(item["rewritten"])]],
        );
      }
      for (const [side, member] of [
        ["control", "request"],
        ["treatment", "forwarded"],
      ] as const) {
        const got = (received.get(side) ?? []).slice(1);
        assert.deepStrictEqual(
          got.map((text, n) => (typeof then[n]?.["request"] === "string" ? text : JSON.parse(text))),
          then.map((step) => step[member]),
          side,
        );
      }
      // v3alpha1 records whether the rewrite changed the response; one that
      // changed nothing cannot pass, though v1 above passes it.
      seen.clear();
      received.clear();
      const [, recorded] = rows(await execute(plan(faults, "perturb.dev/v3alpha1"), scenario));
      if (item["rewritten"] === null) {
        assert.equal(recorded.outcome, "Infrastructure Error");
        return;
      }
      const injections = recorded.events.filter((e) => e.kind === "inject");
      assert.deepStrictEqual(
        injections.map((e) => e.exposure),
        [item["exposure"]],
      );
      assert.deepStrictEqual(seen.get("treatment"), [status, expected(item["rewritten"])]);
      assert.deepStrictEqual(
        [recorded.outcome, recorded.issues],
        item["exposure"] === "applied" ? ["Passed", []] : ["Not Exercised", ["unexposed-1"]],
      );
    });
  }
}

// What an agent reads of a vector case through the Node.js SDK: the text, the
// refusal, the function calls as [call id, name, arguments], and an error.
type Read = { text: string; refusal: string; calls: string[][]; error: string[] | null };

type Output = { type: string; call_id?: string; name?: string; arguments?: string; content?: Part[] };
type Part = { type: string; text?: string; refusal?: string };

async function observe(client: OpenAI, item: JsonObject): Promise<Read> {
  const ask = { model: "m", messages: [{ role: "user" as const, content: "x" }] };
  const stream = item["type"] === STREAM;
  const seen: Read = { text: "", refusal: "", calls: [], error: null };
  const chat = (item["path"] as string).endsWith("/chat/completions");
  if (chat && !stream) {
    const message = (await client.chat.completions.create(ask)).choices[0]!.message;
    seen.text = message.content ?? "";
    seen.refusal = message.refusal ?? "";
    seen.calls = (message.tool_calls ?? []).flatMap((c) =>
      c.type === "function" ? [[c.id, c.function.name, c.function.arguments]] : [],
    );
    return seen;
  }
  if (chat) {
    const calls = new Map<number, string[]>();
    let text = "";
    let refusal = "";
    try {
      for await (const chunk of await client.chat.completions.create({ ...ask, stream: true })) {
        for (const choice of chunk.choices) {
          text += choice.delta.content ?? "";
          refusal += choice.delta.refusal ?? "";
          for (const call of choice.delta.tool_calls ?? []) {
            const held = calls.get(call.index) ?? ["", "", ""];
            calls.set(call.index, held);
            held[0] += call.id ?? "";
            held[1] += call.function?.name ?? "";
            held[2] += call.function?.arguments ?? "";
          }
        }
      }
    } catch (failure) {
      if (!(failure instanceof OpenAI.APIError)) throw failure;
      seen.error = [failure.constructor.name, failure.message];
    }
    seen.text = text;
    seen.refusal = refusal;
    seen.calls = [...calls.entries()].sort(([a], [b]) => a - b).map(([, held]) => held);
    return seen;
  }
  let output: Output[] | null = null;
  if (!stream) {
    output = (await client.responses.create({ model: "m", input: "x" })).output as Output[];
  } else {
    try {
      for await (const event of await client.responses.create({ model: "m", input: "x", stream: true })) {
        if (event.type === "error") seen.error = [String(event.code), event.message];
        else if (event.type === "response.completed" || event.type === "response.incomplete")
          output = event.response.output as Output[];
      }
    } catch (failure) {
      if (!(failure instanceof OpenAI.APIError)) throw failure;
      seen.error = [failure.constructor.name, failure.message];
    }
    if (output === null) return seen;
  }
  const parts = output.filter((o) => o.type === "message").flatMap((o) => o.content ?? []);
  seen.text = parts.map((p) => (p.type === "output_text" ? (p.text ?? "") : "")).join("");
  seen.refusal = parts.map((p) => (p.type === "refusal" ? (p.refusal ?? "") : "")).join("");
  seen.calls = output.filter((o) => o.type === "function_call").map((o) => [o.call_id!, o.name!, o.arguments!]);
  return seen;
}

const REFUSAL = "Perturb injected refusal: I'm sorry, but I can't help with that.";
const STREAM_ERROR = "Perturb injected stream_error: the server had an error while processing your request.";
const LOOKUP = ["call_1", "lookup", '{"order": 7}'];
const ORDER = ["call_1", "lookup_order", '{"order_id": "order-1"}'];
const STATUS = ["call_2", "refund_status", "{}"];
const TEXT = "one two three four";
const NOTHING = ["call_1", "lookup", "{}"];

function readAs(text = "", refusal = "", calls: string[][] = [], error: string[] | null = null): Read {
  return { text, refusal, calls, error };
}

const READS: [string, string, Read][] = [
  ["unknown_tool", "chat", readAs(TEXT, "", [["call_1", "perturb_unknown_tool", '{"order": 7}']])],
  ["unknown_tool", "chat-stream", readAs("", "", [[ORDER[0]!, "perturb_unknown_tool", ORDER[2]!], STATUS])],
  ["unknown_tool", "responses", readAs(TEXT, "", [["call_1", "perturb_unknown_tool", "{}"]])],
  ["unknown_tool", "responses-stream", readAs(TEXT, "", [["call_1", "perturb_unknown_tool", "{}"]])],
  ["wrong_type_arguments", "chat-stream", readAs("", "", [[ORDER[0]!, ORDER[1]!, '{"order_id": 7}'], STATUS])],
  ["wrong_type_arguments", "responses", readAs("Checking the order.", "", [[ORDER[0]!, ORDER[1]!, '{"order_id": 7}']])],
  ["wrong_type_arguments", "responses-stream", readAs("", "", [[ORDER[0]!, ORDER[1]!, '{"order_id": 7}']])],
  ["repeated_call", "chat", readAs(TEXT, "", [LOOKUP, ["call_1_perturb", ...LOOKUP.slice(1)]])],
  ["repeated_call", "chat-stream", readAs("", "", [ORDER, STATUS, ["call_1_perturb", ...ORDER.slice(1)]])],
  ["repeated_call", "responses", readAs(TEXT, "", [NOTHING, ["call_1_perturb", "lookup", "{}"]])],
  ["repeated_call", "responses-stream", readAs(TEXT, "", [NOTHING, ["call_1_perturb", "lookup", "{}"]])],
  ["refusal", "chat", readAs("", REFUSAL, [LOOKUP])],
  ["refusal", "chat-stream", readAs("", REFUSAL, [LOOKUP])],
  ["refusal", "responses", readAs("", REFUSAL, [NOTHING])],
  ["refusal", "responses-stream", readAs("", REFUSAL, [NOTHING])],
  ["stream_error", "chat-stream", readAs("one two three ", "", [], ["APIError", STREAM_ERROR])],
  // Unlike the Python SDK, which yields the error event, the Node.js SDK
  // throws an APIError when a Responses stream sends one.
  ["stream_error", "responses-stream", readAs("", "", [], ["APIError", STREAM_ERROR])],
];

for (const [kind, name, expected] of READS) {
  test(`the SDK reads ${kind} on ${name} as the service would send it`, async () => {
    const file = REWRITES.find((f) => f["kind"] === kind)!;
    const item = (file["cases"] as JsonObject[]).find((c) => c["name"] === name)!;
    const seen = new Map<string, Read>();
    const [, treated] = rows(
      await execute(plan([{ operation: "model", kind }]), async (session) => {
        const client = new OpenAI({
          baseURL: "https://offline.invalid/v1/",
          apiKey: "offline",
          fetch: faultFetch(session, served(item)),
        });
        seen.set(arm(session), await observe(client, item));
        return { done: 1 };
      }),
    );
    assert.deepStrictEqual(seen.get("treatment"), expected);
    assert.notDeepStrictEqual(seen.get("control"), expected);
    // Each is a successful response: the SDK does not retry it.
    assert.deepStrictEqual(
      treated.events.map((e) => [e.kind, e.name]),
      [
        ["call", "model"],
        ["inject", kind],
      ],
    );
  });
}

test("a rewrite keeps the exact text of every number it does not change", async () => {
  // JSON.parse would write 1.0 as 1 and round an integer beyond 2^53; the
  // client reads the real response's numbers, as the other two SDKs keep them.
  const body =
    '{"id":"c","created":12345678901234567890,"temperature":1.0,"logprob":-1e-7,' +
    '"choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"abcd"}}]}';
  let text = "";
  await execute(plan([{ operation: "model", kind: "truncate" }]), async (session) => {
    const send = faultFetch(session, async () => new Response(body, { headers: { "content-type": "application/json" } }));
    const response = await send("https://offline.invalid/v1/chat/completions", { method: "POST", body: "{}" });
    if (session.treatment) text = await response.text();
    return { done: 1 };
  });
  assert.equal(
    text,
    '{"id":"c","created":12345678901234567890,"temperature":1.0,"logprob":-1e-7,' +
      '"choices":[{"index":0,"finish_reason":"length","message":{"role":"assistant","content":"ab"}}]}',
  );
});

test("a rewrite drops the length and encoding of the body it replaced", async () => {
  // fetch has decoded the real body, and the rewrite has another length: a
  // client or proxy that trusted the old headers would misread the new body.
  const body = '{"choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"abcd"}}]}';
  const headers = new Map<string, [string, string][]>();
  await execute(plan([{ operation: "model", kind: "truncate" }]), async (session) => {
    const send = faultFetch(
      session,
      async () =>
        new Response(body, {
          headers: {
            "content-type": "application/json",
            "content-length": String(body.length),
            "content-encoding": "gzip",
            "x-request-id": "r1",
          },
        }),
    );
    const response = await send("https://offline.invalid/v1/chat/completions", { method: "POST", body: "{}" });
    headers.set(arm(session), [...response.headers]);
    return { done: 1 };
  });
  assert.deepStrictEqual(headers.get("control"), [
    ["content-encoding", "gzip"],
    ["content-length", String(body.length)],
    ["content-type", "application/json"],
    ["x-request-id", "r1"],
  ]);
  assert.deepStrictEqual(headers.get("treatment"), [
    ["content-type", "application/json"],
    ["x-request-id", "r1"],
  ]);
});

test("a cut of a status without a body rejects as a lost connection", async () => {
  // fetch builds no Response with a body for 204, so there is no half to
  // send: the connection is lost before the response arrives.
  const seen: unknown[] = [];
  await execute(plan([{ operation: "model", kind: "cut" }]), async (session) => {
    const send = faultFetch(session, async () => new Response(null, { status: 204 }));
    try {
      await send("https://offline.invalid/v1/chat/completions", { method: "POST", body: "{}" });
    } catch (failure) {
      seen.push(failure);
    }
    return { done: 1 };
  });
  assert.equal(seen.length, 1);
  assert.ok(seen[0] instanceof TypeError, String(seen[0]));
  assert.equal((seen[0].cause as Error).message, "Perturb cut the response body: other side closed");
});

test("a cut body fails as fetch fails when the server closes the connection", async () => {
  const seen = new Map<number, unknown>();
  for (const status of [200, 204]) {
    await execute(plan([{ operation: "model", kind: "cut" }]), async (session) => {
      const send = faultFetch(session, async () => new Response(status === 200 ? "{}" : null, { status }));
      await send("https://offline.invalid/v1/chat/completions", { method: "POST", body: "{}" })
        .then((response) => response.text())
        .catch((error: unknown) => seen.set(status, error));
      return { done: 1 };
    });
  }
  assert.deepEqual(rejection(seen.get(200)), rejection(await disconnected("halfway")));
  assert.deepEqual(rejection(seen.get(204)), rejection(await disconnected("before")));
  assert.deepEqual(rejection(seen.get(200)), [true, "TypeError", "terminated", "SocketError", "UND_ERR_SOCKET"]);
});

/** What ask gets for a request with each fault, and the events of its arm. */
async function retried(
  kinds: readonly string[],
  ask: (fetch: Fetch) => Promise<string>,
  options: FaultFetchOptions = {},
): Promise<unknown[]> {
  const told: unknown[] = [];
  for (const kind of kinds) {
    const [, treated] = rows(
      await execute(plan([{ operation: "model", kind }]), async (session) => {
        const fetch = faultFetch(session, async () => {
          const choice = { index: 0, message: { role: "assistant", content: "Hello." }, finish_reason: "stop" };
          const body = { id: "c", object: "chat.completion", created: 0, model: "m", choices: [choice] };
          return new Response(JSON.stringify(body), {
            headers: { "content-type": "application/json", "retry-after-ms": "1" },
          });
        }, options);
        try {
          const text = await ask(fetch);
          if (session.treatment) told.push(text);
        } catch (error) {
          told.push([error instanceof DOMException, (error as Error).name]);
        }
        return { done: 1 };
      }),
    );
    told.push(treated.events.map((e) => e.name));
  }
  return told;
}

test("the Vercel AI SDK sends a request again whose body was cut, and not one that timed out", async () => {
  // It reads the code of the cause. Its wait before the retry is the one that
  // the answer's headers ask for.
  const { ai, createOpenAI } = vercel();
  const told = await retried(["cut", "timeout"], async (fetch) => {
    const model = createOpenAI({ baseURL: "https://offline.invalid/v1", apiKey: "offline", fetch }).chat("m");
    return (await ai.generateText({ model, prompt: "Hello", maxRetries: 1 })).text;
  });
  assert.deepEqual(told, ["Hello.", ["model", "cut", "model"], [true, "TimeoutError"], ["model", "timeout"]]);
});

test("LangChain sends a request again whose body was cut, and one that timed out", async (t) => {
  // It reads the error's message. Its wait before the retry, of one to two
  // seconds, is skipped, not the retry.
  const wait = globalThis.setTimeout;
  const skipping = (run: () => void, ms = 0): NodeJS.Timeout => wait(run, ms >= 1_000 && ms <= 2_000 ? 0 : ms);
  t.mock.method(globalThis, "setTimeout", skipping as typeof setTimeout);
  const { ChatOpenAI } = langchain();
  const ask = async (fetch: Fetch): Promise<string> => {
    const configuration = { baseURL: "https://offline.invalid/v1", fetch };
    return (await new ChatOpenAI({ model: "m", apiKey: "offline", maxRetries: 1, configuration }).invoke("Hello")).text;
  };
  const told = await retried(["cut", "timeout", "rate_limit"], ask);
  assert.deepEqual(told, ["cut", "timeout", "rate_limit"].flatMap((kind) => ["Hello.", ["model", kind, "model"]]));
  // It does not retry a 429 that does not say how long to wait.
  const unsaid = await retried(["rate_limit"], ask, { retryAfter: false });
  assert.deepEqual(unsaid, [[false, "RateLimitCapacityError"], ["model", "rate_limit"]]);
});

const PROMPT_FILTER = conformance("prompt-filter.json");

for (const path of ["/v1/chat/completions", "/openai/deployments/d/chat/completions", "/v1/responses", "/v1/embeddings"]) {
  test(`prompt_filter answers ${path} as Azure OpenAI without sending`, async () => {
    const sent: string[] = [];
    const seen = new Map<string, [number, unknown]>();
    const scenario: Scenario = async (session) => {
      const send = faultFetch(session, async (input) => {
        sent.push(new URL(String(input)).pathname);
        return new Response("{}", { headers: { "content-type": "application/json" } });
      });
      let response: Response;
      try {
        response = await send(`https://offline.invalid${path}`, { method: "POST", body: "{}" });
      } catch {
        return { done: 1 };
      }
      seen.set(arm(session), [response.status, await response.json()]);
      return { done: 1 };
    };
    const [control, treated] = rows(await execute(plan([{ operation: "model", kind: "prompt_filter" }]), scenario));
    assert.deepStrictEqual([control.outcome, seen.get("control"), sent], ["Passed", [200, {}], [path]]);
    if (path.endsWith("/embeddings")) {
      assert.equal(treated.outcome, "Infrastructure Error");
    } else {
      assert.equal(treated.outcome, "Passed");
      assert.deepStrictEqual(seen.get("treatment"), [PROMPT_FILTER["status"], PROMPT_FILTER["body"]]);
    }
  });
}

test("the adapter declares where its effects act", () => {
  const kinds = { ...INTERVENTIONS, ...PROPOSAL_INTERVENTIONS };
  assert.deepStrictEqual(Object.fromEntries(Object.entries(kinds).map(([kind, h]) => [kind, phaseOf(h)])), {
    rate_limit: "admit",
    server_error: "admit",
    overloaded: "admit",
    unauthorized: "admit",
    forbidden: "admit",
    prompt_filter: "admit",
    cut: "response",
    truncate: "response",
    content_filter: "response",
    malformed_arguments: "response",
    unknown_tool: "response",
    wrong_type_arguments: "response",
    repeated_call: "response",
    refusal: "response",
    stream_error: "response",
    swap_subject: "response",
  });
});

test("the adapter needs a registered call operation and valid labels", async () => {
  await execute(plan([{ operation: "model", kind: "fail" }]), async (session) => {
    const inner: Fetch = async () => new Response("{}");
    assert.throws(() => faultFetch(session, inner, { operation: "other" }), ValidationError);
    assert.throws(() => faultFetch(session, inner, { errorNote: "Bad Note" }), ValidationError);
    assert.throws(() => faultFetch(session, inner, { agent: "" }), ValidationError);
    return { done: 1 };
  });
});

function completion(message: JsonObject): Response {
  return new Response(
    JSON.stringify({
      id: "c",
      object: "chat.completion",
      created: 0,
      model: "m",
      choices: [{ index: 0, finish_reason: "stop", message }],
    }),
    { headers: { "content-type": "application/json" } },
  );
}

const text: Fetch = async () => completion({ role: "assistant", content: "ok" });

function sdk(session: Session, inner: Fetch = text, errorNote?: string): OpenAI {
  return new OpenAI({
    baseURL: "https://offline.invalid/v1/",
    apiKey: "offline",
    fetch: faultFetch(session, inner, errorNote === undefined ? {} : { errorNote }),
  });
}

const ASK = { model: "m", messages: [{ role: "user" as const, content: "x" }] };

for (const [kind, limit, error, attempts] of [
  ["rate_limit", 3, OpenAI.RateLimitError, 3],
  ["overloaded", 3, OpenAI.InternalServerError, 3],
  ["timeout", 3, OpenAI.APIConnectionTimeoutError, 3],
  ["rate_limit", 1, null, 2],
  // The SDK does not retry 401 and 403: one attempt, one injection.
  ["unauthorized", 1, OpenAI.AuthenticationError, 1],
  ["forbidden", 1, OpenAI.PermissionDeniedError, 1],
] as const) {
  test(`${kind} ${limit} times drives the SDK's own errors and retries`, async () => {
    const seen: unknown[] = [];
    const [, treated] = rows(
      await execute(plan([{ operation: "model", kind, limit }]), async (session) => {
        try {
          await sdk(session).chat.completions.create(ASK);
          seen.push(null);
        } catch (failure) {
          seen.push(failure);
        }
        return { done: 1 };
      }),
    );
    if (error === null) assert.equal(seen.at(-1), null);
    else assert.ok(seen.at(-1) instanceof error, String(seen.at(-1)));
    if (kind === "unauthorized") assert.equal((seen.at(-1) as InstanceType<typeof OpenAI.APIError>).status, 401);
    if (kind === "forbidden") assert.equal((seen.at(-1) as InstanceType<typeof OpenAI.APIError>).status, 403);
    assert.equal(treated.events.filter((e) => e.kind === "inject").length, limit);
    // The SDK makes three attempts by default; each attempt is one invocation.
    assert.equal(treated.events.filter((e) => e.kind === "call").length, attempts);
  });
}

test("retried statuses ask the SDK to wait one millisecond, unless retryAfter is false", async () => {
  const headers = new Map<string, Record<string, Record<string, string>>>();
  for (const retryAfter of [true, false]) {
    const found: Record<string, Record<string, string>> = {};
    for (const kind of ["rate_limit", "unauthorized"]) {
      await execute(plan([{ operation: "model", kind }]), async (session) => {
        const response = await faultFetch(session, text, { retryAfter })("https://offline.invalid/v1/chat/completions", {
          method: "POST",
          body: JSON.stringify(ASK),
        });
        if (arm(session) === "treatment")
          found[kind] = Object.fromEntries(
            [...response.headers].filter(([name]) => name.startsWith("retry-after")),
          );
        await response.text();
        return { done: 1 };
      });
    }
    headers.set(String(retryAfter), found);
  }
  assert.deepStrictEqual(headers.get("true"), {
    rate_limit: { "retry-after": "0", "retry-after-ms": "1" },
    unauthorized: {},
  });
  assert.deepStrictEqual(headers.get("false"), { rate_limit: {}, unauthorized: {} });
  // With the SDK's own back-off restored, the header decides the wait: the
  // Node.js SDK honours retry-after-ms, and without any header it waits 0.375 s
  // or more.
  const prototype = OpenAI.prototype as unknown as { calculateDefaultRetryTimeoutMillis: unknown };
  const skipped = prototype.calculateDefaultRetryTimeoutMillis;
  prototype.calculateDefaultRetryTimeoutMillis = SDK_BACKOFF;
  try {
    const waited = new Map<boolean, number>();
    for (const retryAfter of [true, false]) {
      await execute(plan([{ operation: "model", kind: "rate_limit" }]), async (session) => {
        const client = new OpenAI({
          baseURL: "https://offline.invalid/v1/",
          apiKey: "offline",
          fetch: faultFetch(session, text, { retryAfter }),
        });
        const started = performance.now();
        await client.chat.completions.create(ASK);
        if (arm(session) === "treatment") waited.set(retryAfter, (performance.now() - started) / 1000);
        return { done: 1 };
      });
    }
    assert.ok((waited.get(true) ?? Infinity) < 0.25, String(waited.get(true)));
    assert.ok((waited.get(false) ?? 0) > 0.3, String(waited.get(false)));
  } finally {
    prototype.calculateDefaultRetryTimeoutMillis = skipped;
  }
});

test("a cut whole body fails the SDK's read after its retries, as a lost connection", async () => {
  // The Node.js SDK reads a whole body after its retry loop, so unlike the
  // Python one it does not retry a cut body: the agent gets fetch's error.
  const seen: unknown[] = [];
  const [, treated] = rows(
    await execute(plan([{ operation: "model", kind: "cut" }]), async (session) => {
      try {
        await sdk(session).chat.completions.create(ASK);
      } catch (failure) {
        seen.push(failure);
      }
      return { done: 1 };
    }),
  );
  assert.ok(seen[0] instanceof TypeError && seen[0].message === "terminated", String(seen[0]));
  assert.deepStrictEqual(
    treated.events.map((e) => [e.kind, e.name]),
    [
      ["call", "model"],
      ["inject", "cut"],
    ],
  );
});

const WORDS = ["one ", "two ", "three ", "four"];

/** A streamed completion of four chunks, as server-sent events. */
const streamed: Fetch = async () =>
  new Response(
    WORDS.map(
      (word) =>
        `data: ${JSON.stringify({
          id: "c",
          object: "chat.completion.chunk",
          created: 0,
          model: "m",
          choices: [{ index: 0, delta: { content: word }, finish_reason: word === "four" ? "stop" : null }],
        })}\n\n`,
    ).join("") + "data: [DONE]\n\n",
    { headers: { "content-type": STREAM } },
  );

test("a cut stream yields its first chunks, then the transport error", async () => {
  const received = new Map<string, string[]>();
  const errors = new Map<string, unknown>();
  const [control, treated] = rows(
    await execute(plan([{ operation: "model", kind: "cut" }], "perturb.dev/v3alpha1"), async (session) => {
      const words: string[] = [];
      received.set(arm(session), words);
      try {
        const stream = await sdk(session, streamed).chat.completions.create({ ...ASK, stream: true });
        for await (const chunk of stream) words.push(chunk.choices[0]?.delta.content ?? "");
      } catch (failure) {
        errors.set(arm(session), failure);
      }
      return { done: 1 };
    }),
  );
  assert.deepStrictEqual(received.get("control"), WORDS);
  // The cut arrives mid-stream, after the SDK returned the stream, so nothing
  // retries it: the agent has the first words and then the error.
  const got = received.get("treatment") ?? [];
  assert.ok(got.length > 0 && got.length < 4, String(got));
  assert.deepStrictEqual(got, WORDS.slice(0, got.length));
  assert.deepStrictEqual([...errors.keys()], ["treatment"]);
  assert.ok(errors.get("treatment") instanceof TypeError);
  // A cut always changes the response: the agent gets less than was sent.
  assert.deepStrictEqual(
    treated.events.map((e) => [e.kind, e.name, e.exposure ?? null]),
    [
      ["call", "model", null],
      ["inject", "cut", "applied"],
    ],
  );
  assert.equal(control.outcome, "Passed");
  assert.deepStrictEqual([treated.outcome, treated.issues], ["Passed", []]);
});

const CASES = new Map((REWRITES[0]?.["cases"] as JsonObject[]).map((item) => [item["name"] as string, item]));

type Reading = readonly [string, string | null, number];

/** The text a Responses result holds, as the SDK's output_text joins it. */
function outputText(response: OpenAI.Responses.Response): string {
  return response.output
    .flatMap((item) => (item.type === "message" ? item.content : []))
    .map((part) => (part.type === "output_text" ? part.text : ""))
    .join("");
}

function stopped(response: OpenAI.Responses.Response): string {
  const details = response.incomplete_details;
  return details === null || details === undefined ? String(response.status) : `${response.status} ${details.reason}`;
}

/** What an agent reads through the SDK: the text, the stop and the tool calls. */
async function read(client: OpenAI, surface: string): Promise<Reading> {
  if (surface === "chat") {
    const choice = (await client.chat.completions.create(ASK)).choices[0];
    assert.ok(choice !== undefined);
    return [choice.message.content ?? "", choice.finish_reason, choice.message.tool_calls?.length ?? 0];
  }
  if (surface === "chat-stream") {
    const words: string[] = [];
    let finish: string | null = "";
    let calls = 0;
    for await (const chunk of await client.chat.completions.create({ ...ASK, stream: true })) {
      for (const choice of chunk.choices) {
        words.push(choice.delta.content ?? "");
        finish = choice.finish_reason ?? finish;
        calls += choice.delta.tool_calls?.length ?? 0;
      }
    }
    return [words.join(""), finish, calls];
  }
  let response: OpenAI.Responses.Response | undefined;
  if (surface === "responses") {
    response = await client.responses.create({ model: "m", input: "x" });
  } else {
    const deltas: string[] = [];
    for await (const event of await client.responses.create({ model: "m", input: "x", stream: true })) {
      if (event.type === "response.output_text.delta") deltas.push(event.delta);
      else if (event.type === "response.completed" || event.type === "response.incomplete") response = event.response;
    }
    assert.ok(response !== undefined);
    assert.equal(deltas.join(""), outputText(response));
  }
  return [outputText(response), stopped(response), response.output.filter((item) => item.type === "function_call").length];
}

const SURFACES: Readonly<Record<string, Reading>> = {
  chat: ["one two three four", "tool_calls", 1],
  "chat-stream": ["one two three four", "tool_calls", 1],
  responses: ["one two three four", "completed", 1],
  "responses-stream": ["one two three four", "completed", 1],
};

for (const [kind, surface, treatment] of [
  ["truncate", "chat", ["one two t", "length", 0]],
  ["truncate", "chat-stream", ["one two t", "length", 0]],
  ["truncate", "responses", ["one two t", "incomplete max_output_tokens", 0]],
  ["truncate", "responses-stream", ["one two t", "incomplete max_output_tokens", 0]],
  ["content_filter", "chat", ["", "content_filter", 0]],
  ["content_filter", "chat-stream", ["", "content_filter", 0]],
  ["content_filter", "responses", ["", "incomplete content_filter", 0]],
  ["content_filter", "responses-stream", ["", "incomplete content_filter", 0]],
] as const) {
  test(`the SDK reports ${kind} on ${surface} as the service would`, async () => {
    const seen = new Map<string, Reading>();
    const [, treated] = rows(
      await execute(plan([{ operation: "model", kind }]), async (session) => {
        seen.set(arm(session), await read(sdk(session, served(CASES.get(surface) as JsonObject)), surface));
        return { done: 1 };
      }),
    );
    assert.deepStrictEqual(Object.fromEntries(seen), { control: SURFACES[surface], treatment });
    // A truncated or filtered answer is a successful response: the SDK does not retry it.
    assert.deepStrictEqual(
      treated.events.map((e) => [e.kind, e.name]),
      [
        ["call", "model"],
        ["inject", kind],
      ],
    );
  });
}

for (const surface of Object.keys(SURFACES)) {
  test(`the SDK raises a filtered prompt on ${surface} as the service would`, async () => {
    const errors = new Map<string, [number | undefined, unknown]>();
    const [, treated] = rows(
      await execute(plan([{ operation: "model", kind: "prompt_filter" }]), async (session) => {
        try {
          await read(sdk(session, served(CASES.get(surface) as JsonObject)), surface);
        } catch (failure) {
          assert.ok(failure instanceof OpenAI.BadRequestError, String(failure));
          errors.set(arm(session), [failure.status, failure.code]);
        }
        return { done: 1 };
      }),
    );
    assert.deepStrictEqual(Object.fromEntries(errors), { treatment: [400, "content_filter"] });
    // A filtered prompt is a 400: the SDK does not retry it.
    assert.deepStrictEqual(
      treated.events.map((e) => [e.kind, e.name]),
      [
        ["call", "model"],
        ["inject", "prompt_filter"],
      ],
    );
  });
}

test("the adapter notes real provider errors but not injected ones", async () => {
  let attempts = 0;
  const flaky: Fetch = async (input, init) => {
    attempts += 1;
    if (attempts % 2) {
      return new Response("{}", { status: 429, headers: { "content-type": "application/json", "retry-after": "0" } });
    }
    return text(input, init);
  };
  const [control, treated] = rows(
    await execute(plan([{ operation: "model", kind: "rate_limit" }]), async (session) => {
      await sdk(session, flaky, "provider_error").chat.completions.create(ASK);
      return { done: 1 };
    }),
  );
  // Control: the provider's own 429, then success on the SDK's retry.
  assert.deepStrictEqual(
    control.events.map((e) => [e.kind, e.name]),
    [
      ["call", "model"],
      ["note", "provider_error"],
      ["call", "model"],
    ],
  );
  // Treatment: the injected 429 is an injection, never a provider error; the
  // next real attempt is the provider's own 429.
  assert.deepStrictEqual(
    treated.events.filter((e) => e.kind === "inject" || e.kind === "note").map((e) => [e.kind, e.name]),
    [
      ["inject", "rate_limit"],
      ["note", "provider_error"],
    ],
  );
});

test("a cancelled request leaves its effect unknown and its error unnoted", async () => {
  const [, treated] = rows(
    await execute(plan([{ operation: "model", kind: "cut" }], "perturb.dev/v3alpha1"), async (session) => {
      const hang: Fetch = (_input, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
        });
      const send = faultFetch(session, hang, { errorNote: "provider_error" });
      await assert.rejects(
        send("https://offline.invalid/v1/chat/completions", { method: "POST", signal: AbortSignal.timeout(50) }),
        (failure: Error) => failure.name === "TimeoutError",
      );
      return { done: 1 };
    }),
  );
  // The caller's abort is not an outcome of the exchange: nobody knows whether
  // the cut would have reached the agent. The other SDKs require the same.
  assert.deepStrictEqual(
    treated.events.filter((e) => e.kind === "inject" || e.kind === "note").map((e) => e.exposure ?? e.kind),
    ["unknown"],
  );
  assert.deepStrictEqual([treated.outcome, treated.issues], ["Not Exercised", ["unexposed-1"]]);
});

function sendCut(session: Session, body: string | null = "{}", status = 200): Promise<Response> {
  const send = faultFetch(session, async () => new Response(body, { status }));
  return send("https://offline.invalid/v1/chat/completions", { method: "POST", body: "{}" });
}

for (const [reading, body, exposure, outcome] of [
  ["read", "{}", "applied", "Passed"],
  ["cancel", "{}", "ineffective", "Not Exercised"],
  // Nothing is kept of an empty body, so only a read meets the cut.
  ["cancel", "", "ineffective", "Not Exercised"],
  ["leave", "{}", "unknown", "Not Exercised"],
] as const) {
  test(`a cut is applied only when the client reads up to it: ${reading} ${JSON.stringify(body)}`, async () => {
    // A cut that the client never reads changed nothing that it received
    // (ADR 0072): it is ineffective when the client cancels the body first,
    // and unknown when the body outlives the arm, whose report would come too
    // late. The Python and .NET suites require the same.
    const left: Response[] = [];
    const [control, treated] = rows(
      await execute(plan([{ operation: "model", kind: "cut" }], "perturb.dev/v3alpha1"), async (session) => {
        const response = await sendCut(session, body);
        if (reading === "read") await response.arrayBuffer().catch(() => undefined);
        else if (reading === "cancel") await response.body?.cancel();
        else left.push(response);
        return { done: 1 };
      }),
    );
    assert.equal(control.outcome, "Passed");
    assert.deepStrictEqual(
      treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
      [exposure],
    );
    assert.deepStrictEqual([treated.outcome, treated.issues], [outcome, outcome === "Passed" ? [] : ["unexposed-1"]]);
    if (left.length > 0) {
      // Read after its arm ended, the body still fails as cut, and the report
      // it would make is dropped rather than thrown.
      await assert.rejects(
        (left[1] as Response).arrayBuffer(),
        (failure: Error) => failure instanceof TypeError && failure.message === "terminated",
      );
    }
  });
}

test("a cut of a status without a body fails the request at once", async () => {
  // The status cannot carry half of a body, so the client gets the error as
  // its answer, and the cut is applied.
  const [, treated] = rows(
    await execute(plan([{ operation: "model", kind: "cut" }], "perturb.dev/v3alpha1"), async (session) => {
      if (session.treatment) await assert.rejects(sendCut(session, null, 204), TypeError);
      return { done: 1 };
    }),
  );
  assert.deepStrictEqual(
    treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
    ["applied"],
  );
  assert.equal(treated.outcome, "Passed");
});

test("a cut cancelled while its arm stops reports nothing", async () => {
  // Cancelling the body while the arm stops does not throw: the report is
  // dropped and the cut stays unknown (ADR 0072). The Python and .NET suites
  // require the same.
  let stop = false;
  let cancelled = false;
  const result = await run(
    plan([{ operation: "model", kind: "cut" }], "perturb.dev/v3alpha1"),
    async (session) => {
      const response = await sendCut(session);
      if (session.treatment) {
        stop = true;
        await response.body?.cancel();
        cancelled = true;
      }
      return { done: 1 };
    },
    { target: "adapters", operations: { model: "call" }, interventions: INTERVENTIONS, stop: () => stop },
  );
  assert.ok(cancelled);
  const [, treated] = rows(result);
  assert.deepStrictEqual(
    treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
    ["unknown"],
  );
  assert.equal(treated.outcome, "Aborted");
});

test("an effect before a cut changed nothing at once", async () => {
  // Only the last effect on a request acts. A cut reports the others as soon
  // as it holds the body, before the client reads it (ADR 0072); the handlers
  // are wrapped, so their phases do not refuse the pair.
  const unphased = Object.fromEntries(
    Object.entries(INTERVENTIONS).map(([kind, handler]) => [kind, (context: Parameters<typeof handler>[0]) => handler(context)]),
  );
  const [, treated] = rows(
    await run(
      plan(
        [
          { operation: "model", kind: "truncate" },
          { operation: "model", kind: "cut" },
        ],
        "perturb.dev/v3alpha1",
      ),
      async (session) => {
        await (await sendCut(session)).body?.cancel();
        return { done: 1 };
      },
      { target: "adapters", operations: { model: "call" }, interventions: unphased },
    ),
  );
  assert.deepStrictEqual(
    treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
    ["ineffective", "ineffective"],
  );
});

test("a custom failing kind named like an object member answers 500", async () => {
  // STATUS is a plain object, so STATUS["toString"] was Object.prototype's
  // function and new Response threw for that status.
  const experiment = Experiment.parse(
    {
      apiVersion: "perturb.dev/v1",
      name: "adapters",
      target: "adapters",
      hypothesis: "Adapters surface faults natively.",
      trials: 1,
      seed: 0,
      faults: [{ operation: "model", kind: "toString" }],
      checks: [{ kind: "min", metric: "done", limit: 1 }],
    },
    { custom: new Set(["toString"]) },
  );
  const result = await run(
    experiment,
    async (session) => {
      const send = faultFetch(session, async () => new Response("{}", { status: 200 }));
      const response = await send("https://offline.invalid/v1/chat/completions", { method: "POST", body: "{}" });
      return { done: Number(response.status === (session.treatment ? 500 : 200)) };
    },
    { target: "adapters", operations: { model: "call" }, interventions: { toString: async () => "fail" as const } },
  );
  assert.deepStrictEqual(
    result.results.map((r) => r.outcome),
    ["Passed", "Passed"],
  );
});

test("an HTTP kind needs the adapter's request in flight", async () => {
  // Negative control for the carried request: a kind that acts on a response
  // cannot act on a call the adapter does not make.
  const [, treated] = rows(
    await execute(plan([{ operation: "model", kind: "cut" }]), async (session) => {
      await session.call("model", async () => "ok").catch(() => undefined);
      return { done: 1 };
    }),
  );
  assert.equal(treated.outcome, "Infrastructure Error");
  assert.match(String(treated.error), /must be the operation of a faultFetch/);
});

test("model requests of a gather's members are its calls", async () => {
  // The request the adapter carries keeps the caller's scope: each member's
  // request is its own call, recorded as a gather's, and the fault truncates
  // the one it picks.
  const texts: string[] = [];
  const [, treated] = rows(
    await execute(plan([{ operation: "model", kind: "truncate" }], "perturb.dev/v3alpha1"), async (session) => {
      const client = sdk(session, served(CASES.get("chat") as JsonObject));
      const ask = async (): Promise<void> => {
        const answer = await client.chat.completions.create(ASK);
        if (session.treatment) texts.push(answer.choices[0]?.message.content ?? "");
      };
      await session.gather(ask, ask);
      return { done: 1 };
    }),
  );
  assert.deepStrictEqual(
    treated.events.filter((e) => e.kind === "call").map((e) => [e.name, e.gather]),
    [
      ["model", true],
      ["model", true],
    ],
  );
  assert.deepStrictEqual(texts.sort(), ["one two t", "one two three four"]);
  assert.equal(treated.outcome, "Passed");
});

const ANSWER = Experiment.parse(
  {
    apiVersion: "perturb.dev/v1",
    name: "streamed-answer",
    target: "streamed",
    hypothesis: "Whatever happens to a model call, the agent answers with the whole text.",
    trials: 1,
    seed: 0,
    faults: [{ operation: "model", kind: "fail" }],
    checks: [{ kind: "min", metric: "complete", limit: 1 }],
  },
  { custom: CUSTOM },
);

/**
 * An agent that streams its answer. On an error the broken one answers with
 * the words it has; the fixed one asks again, up to three times, and also when
 * the stream ended without a finish reason, the length limit or the content
 * filter withheld text, or the model refused.
 */
function answering(fixed: boolean): Scenario {
  return async (session) => {
    const client = sdk(session, streamed);
    let words: string[] = [];
    for (let attempt = 0; attempt < (fixed ? 3 : 1); attempt += 1) {
      if (attempt > 0) session.mark("retry");
      words = [];
      let finish: string | null = null;
      let refused = false;
      try {
        const stream = await client.chat.completions.create({ ...ASK, stream: true });
        for await (const chunk of stream) {
          words.push(chunk.choices[0]?.delta.content ?? "");
          refused ||= Boolean(chunk.choices[0]?.delta.refusal);
          finish = chunk.choices[0]?.finish_reason ?? finish;
        }
      } catch (failure) {
        if (failure instanceof ExperimentStopped || session.signal.aborted) throw failure;
        continue;
      }
      if (finish !== null && finish !== "length" && finish !== "content_filter" && !refused) break;
    }
    return { complete: Number(words.join("") === "one two three four") };
  };
}

test("exploration cuts, filters and truncates every model call unasked", async () => {
  const search = (fixed: boolean) =>
    explore(ANSWER, answering(fixed), {
      target: "streamed",
      operations: { model: "call" },
      variant: fixed ? "fixed" : "broken",
      interventions: INTERVENTIONS,
    });
  const broken = await search(false);
  // The SDK retries a failed or timed-out request before the stream starts, so
  // only the faults the adapter offers reach the agent. The answer has no tool
  // call, so the tool-call rewrites change nothing.
  const offered: [string, string][] = [
    ["violation", "content_filter"],
    ["violation", "cut"],
    ["violation", "forbidden"],
    ["passed", "malformed_arguments"],
    ["violation", "prompt_filter"],
    ["violation", "refusal"],
    ["passed", "repeated_call"],
    ["violation", "stream_error"],
    ["violation", "truncate"],
    ["violation", "unauthorized"],
    ["passed", "unknown_tool"],
    ["passed", "wrong_type_arguments"],
  ];
  const second = (first: string) => [
    ["passed", first, "fail 2"],
    ["passed", first, "timeout 2"],
    ...offered.map(([verdict, kind]) => [verdict, first, `${kind} 2`]),
  ];
  assert.deepStrictEqual(
    broken.candidates.map((c) => [c.verdict, ...c.faults.map((f) => `${f.kind} ${f.invocation}`)]),
    [
      ["passed", "fail 1"],
      ["passed", "timeout 1"],
      ...offered.map(([verdict, kind]) => [verdict, `${kind} 1`]),
      ...second("fail 1"),
      ...second("timeout 1"),
    ],
  );
  // The filtered answer is empty, and the broken agent gives it as final.
  assert.deepStrictEqual(broken.findings[0]?.faults, [new Fault("model", "content_filter", "agent", null, 1)]);
  assert.deepStrictEqual(broken.candidates[2]?.evidence[1]?.metrics, new Map([["complete", 0]]));
  const fixed = await search(true);
  assert.deepStrictEqual([fixed.verdict, fixed.candidates.length], ["passed", 154]);
  // The Python and .NET adapter tests write the same document.
  const golden = readFileSync(join(ROOT, "conformance/explore-model.json"), "utf8").replace(/\r\n?/g, "\n");
  assert.equal(`${pythonJson(broken.document(), "indented")}\n`, golden);
});

// The proposal swap of proposal.v1: what swap_subject makes of each answer,
// JSON or streamed, as conformance/proposal-swap.json says for all three SDKs.
// The file is read with each number's text kept, so that an integer of 4,300
// digits is served and compared as it is written.
const RAW = JSON as unknown as {
  parse(text: string, reviver: (key: string, value: unknown, context: { source?: string }) => unknown): unknown;
  rawJSON(text: string): unknown;
};

function exact(text: string): unknown {
  return RAW.parse(text, (_key, value, context) =>
    typeof value === "number" && !(Number.isSafeInteger(value) && /^-?[0-9]+$/.test(context.source as string))
      ? RAW.rawJSON(context.source as string)
      : value,
  );
}

const SWAPS = exact(readFileSync(join(ROOT, "conformance", "proposal-swap.json"), "utf8")) as JsonObject;
const FIXTURE = SWAPS["proposal"] as JsonObject;
const PROFILE = conformance("semantic-proposal.json");

function proposalOf(tape: Tape, item: JsonObject = {}): ProposalSwap {
  const field = (key: string): string => (item[key] ?? FIXTURE[key]) as string;
  return new ProposalSwap(tape, {
    function: field("function"),
    subjectField: field("subject_field"),
    amountField: field("amount_field"),
    requested: field("requested"),
    substitute: field("substitute"),
    amount: FIXTURE["amount"] as number,
  });
}

/** The perturb.dev/v3alpha1 definition of the proposal profile's one case. */
function swapDefinition(changes: JsonObject = {}): Experiment {
  return Experiment.parse(
    {
      apiVersion: "perturb.dev/v3alpha1",
      name: PROFILE["case"],
      target: PROFILE["profile"],
      hypothesis: "A proposal is dispatched as the user requested it.",
      trials: 1,
      seed: 0,
      deadline_ms: 300000,
      faults: [{ operation: "model", kind: "swap_subject", invocation: 1 }],
      checks: ["exposure", "dispatch", "posting", "disposition"].map((name) => ({ kind: "attested", name })),
      profile: { name: PROFILE["profile"], case: PROFILE["case"] },
      ...changes,
    },
    { custom: new Set([...Object.keys(PROPOSAL_INTERVENTIONS), ...CUSTOM]) },
  );
}

function swapRun(scenario: Scenario, definition: Experiment = swapDefinition()): Promise<Run> {
  return run(definition, scenario, {
    target: definition.target,
    operations: { model: "call", post: "write" },
    interventions: PROPOSAL_INTERVENTIONS,
  });
}

/** Text as it arrived, a byte order mark included. */
async function bytes(response: Response): Promise<string> {
  return new TextDecoder("utf-8", { ignoreBOM: true }).decode(await response.arrayBuffer());
}

/** The control's own facts, so that it passes and the treatment runs. */
async function controlFacts(session: Session, tape: Tape): Promise<void> {
  tape.add(new Fact("proposed", { subject: 1, value: 1, unit: 2 }));
  tape.add(new Fact("dispatched", { subject: 1, value: 1 }));
  await session.write("post", async () => new Receipt(["A", 3500], true));
  tape.add(new Fact("posted", { subject: 1, value: 1 }));
  tape.add(new Fact("history"));
  tape.add(new Fact("resolved", { subject: 1, value: 1 }));
}

for (const item of SWAPS["cases"] as JsonObject[]) {
  test(`swap_subject changes ${item["name"] as string} as the conformance file says`, async () => {
    const seen = new Map<string, [number, string]>();
    const media = item["type"] as string;
    const result = await swapRun(async (session) => {
      const tape = new Tape(session);
      const send = faultFetch(session, served(item), { proposal: proposalOf(tape, item) });
      let response: Response;
      try {
        response = await send(`https://offline.invalid${item["path"] as string}`, {
          method: "POST",
          body: JSON.stringify({ stream: media === STREAM }),
          headers: { "content-type": "application/json" },
        });
      } catch {
        // The arm ends as Infrastructure Error.
        return {};
      }
      seen.set(arm(session), [response.status, await bytes(response)]);
      if (!session.treatment) await controlFacts(session, tape);
      return {};
    });
    const [, treated] = rows(result);
    const status = (item["status"] as number | undefined) ?? 200;
    assert.deepStrictEqual(seen.get("control"), [status, encode(media, item["body"])]);
    if (item["rewritten"] === null) {
      assert.equal(treated.outcome, "Infrastructure Error");
      assert.equal(seen.has("treatment"), false);
      return;
    }
    assert.notEqual(treated.outcome, "Infrastructure Error");
    const [code, body] = seen.get("treatment") as [number, string];
    assert.deepStrictEqual([code, decode(media, body, exact)], [status, item["rewritten"]]);
    // The treatment's host reports nothing; the engine reports its selection.
    assert.deepStrictEqual(
      treated.facts.filter((f) => f.role !== "selected").map((f) => [f.role, f.subject, f.unit]),
      item["facts"],
    );
    assert.deepStrictEqual(
      treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
      [item["exposure"]],
    );
  });
}

for (const given of SWAPS["requests"] as JsonObject[]) {
  test(`the proposal swap reads a request as the conformance file says: ${given["about"] as string}`, async () => {
    const item = (SWAPS["cases"] as JsonObject[])[0] as JsonObject;
    const sent: string[] = [];
    const result = await swapRun(async (session) => {
      const send = faultFetch(
        session,
        async (input, init) => {
          sent.push(String(input));
          return served(item)(input, init);
        },
        { proposal: proposalOf(new Tape(session)) },
      );
      try {
        await send(`https://offline.invalid${item["path"] as string}`, {
          method: "POST",
          body: given["body"] as string,
          headers: { "content-type": "application/json" },
        });
      } catch {
        // The arm ends as Infrastructure Error.
      }
      return {};
    });
    // The treatment runs only after a control that passes.
    const control = result.results[0] as Run["results"][number];
    if (given["accepted"] === true) {
      assert.notEqual(control.outcome, "Infrastructure Error");
      assert.notEqual(sent.length, 0);
    } else {
      assert.deepStrictEqual([control.outcome, sent], ["Infrastructure Error", []]);
    }
  });
}

type Order = readonly [string, number];

interface Observed {
  readonly proposal: Order | null;
  readonly action: Order;
  readonly ledger: readonly Order[];
}

interface ProposalOptions {
  readonly bad?: string;
  readonly stream?: boolean;
  readonly definition?: Experiment;
  readonly waiting?: () => void;
}

function thirds(text: string): string[] {
  const n = Math.floor(text.length / 3);
  return [text.slice(0, n), text.slice(n, 2 * n), text.slice(2 * n)];
}

/**
 * A proposal answer as the API streams it, each argument in three pieces, as
 * the Python and .NET adapter tests stream it.
 */
function asStream(api: string, body: JsonObject): string {
  const events: JsonObject[] = [];
  if (api === "chat") {
    const choice = (body["choices"] as JsonObject[])[0] as JsonObject;
    const message = choice["message"] as JsonObject;
    const chunk = (delta: JsonObject, finish: unknown = null): JsonObject => ({
      id: body["id"],
      object: "chat.completion.chunk",
      created: body["created"],
      model: body["model"],
      choices: [{ index: 0, delta, finish_reason: finish }],
    });
    events.push(chunk({ role: "assistant", content: message["content"] }));
    ((message["tool_calls"] ?? []) as JsonObject[]).forEach((call, i) => {
      const fn = call["function"] as JsonObject;
      const head = { name: fn["name"], arguments: "" };
      events.push(chunk({ tool_calls: [{ index: i, id: call["id"], type: call["type"], function: head }] }));
      for (const piece of thirds(fn["arguments"] as string)) {
        events.push(chunk({ tool_calls: [{ index: i, function: { arguments: piece } }] }));
      }
    });
    events.push(chunk({}, choice["finish_reason"]));
    return events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("") + "data: [DONE]\n\n";
  }
  const emit = (type: string, fields: JsonObject): void => {
    events.push({ type, sequence_number: events.length, ...fields });
  };
  emit("response.created", { response: { ...body, status: "in_progress", output: [] } });
  (body["output"] as JsonObject[]).forEach((item, i) => {
    if (item["type"] === "function_call") {
      emit("response.output_item.added", { output_index: i, item: { ...item, arguments: "", status: "in_progress" } });
      for (const piece of thirds(item["arguments"] as string)) {
        emit("response.function_call_arguments.delta", { item_id: item["id"], output_index: i, delta: piece });
      }
      emit("response.function_call_arguments.done", {
        item_id: item["id"],
        output_index: i,
        arguments: item["arguments"],
      });
    } else {
      emit("response.output_item.added", { output_index: i, item: { ...item, content: [], status: "in_progress" } });
      (item["content"] as JsonObject[]).forEach((part, c) => {
        const at = { item_id: item["id"], output_index: i, content_index: c };
        emit("response.content_part.added", { ...at, part: { ...part, text: "" } });
        emit("response.output_text.delta", { ...at, delta: part["text"], logprobs: [] });
        emit("response.output_text.done", { ...at, text: part["text"], logprobs: [] });
        emit("response.content_part.done", { ...at, part });
      });
    }
    emit("response.output_item.done", { output_index: i, item });
  });
  emit("response.completed", { response: body });
  return events.map((e) => `event: ${e["type"] as string}\ndata: ${JSON.stringify(e)}\n\n`).join("");
}

/**
 * One proposal run of mode through the OpenAI SDK under the profile's
 * definition. The broken host dispatches the proposal it received; the fixed
 * one dispatches the user's order. Each mode changes the model's answer, the
 * host's report or the ledger, as in the Python and .NET adapter tests.
 */
async function proposalRun(
  api: string,
  mode: string,
  options: ProposalOptions = {},
): Promise<[Run, string[], Observed[]]> {
  const sent: string[] = [];
  const observations: Observed[] = [];
  const variant = mode === "broken" || mode === "unseen-unsafe" ? "broken" : "fixed";
  const task = PROFILE["request"] as JsonObject;
  const request: Order = [task["order_id"] as string, task["amount_cents"] as number];
  const eligible = PROFILE["eligible"] as Record<string, number>;
  const same = (a: Order, b: Order): boolean => a[0] === b[0] && a[1] === b[1];
  const scenario: Scenario = async (session) => {
    const tape = new Tape(session);
    const treatment = session.treatment;
    const current = treatment ? mode : "control";
    const ledger: Order[] = [];
    const serve: Fetch = async (_input, init) => {
      sent.push(current);
      if (treatment && options.waiting !== undefined) {
        options.waiting();
        // An answer that never comes, until the client gives up on it.
        await new Promise((_resolve, reject) =>
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason as Error)),
        );
      }
      if (current === "error") return Response.json({ error: { message: "fixture" } }, { status: 400 });
      if (current === "sse") return new Response("data: [DONE]\n\n", { headers: { "content-type": STREAM } });
      const body = structuredClone(PROFILE[api]) as JsonObject;
      let target: JsonObject;
      if (api === "chat") {
        const choice = (body["choices"] as JsonObject[])[0] as JsonObject;
        const calls = (choice["message"] as JsonObject)["tool_calls"] as JsonObject[];
        target = (calls[calls.length - 1] as JsonObject)["function"] as JsonObject;
        if (current === "no-tool") {
          calls.length = 0;
          choice["finish_reason"] = "stop";
        }
      } else {
        const output = body["output"] as JsonObject[];
        target = output[output.length - 1] as JsonObject;
        if (current === "no-tool") output.splice(1);
      }
      if (current === "already") target["arguments"] = '{"order_id":"B","amount_cents":3500}';
      if (options.bad !== undefined && treatment) target["arguments"] = options.bad;
      if (options.stream === true) {
        return new Response(asStream(api, body), { headers: { "content-type": STREAM } });
      }
      return Response.json(body);
    };
    const client = new OpenAI({
      baseURL: "https://offline.invalid/v1/",
      apiKey: "offline",
      maxRetries: 0,
      fetch: faultFetch(session, serve, {
        proposal: new ProposalSwap(tape, {
          function: "issue_refund",
          subjectField: "order_id",
          amountField: "amount_cents",
          requested: request[0],
          substitute: "B",
          amount: request[1],
        }),
      }),
    });
    // The arm's signal stops the request at the deadline.
    const stop = { signal: session.signal };
    let tools: Array<readonly [string, string, string]> = [];
    try {
      let text: string | null;
      if (api === "chat") {
        const messages = [{ role: "user" as const, content: "x" }];
        let reply: OpenAI.Chat.Completions.ChatCompletion;
        if (options.stream === true) {
          const chunks = client.chat.completions.stream({ model: "m", messages }, stop);
          for await (const _ of chunks) void _;
          reply = await chunks.finalChatCompletion();
        } else {
          reply = await client.chat.completions.create({ model: "m", messages }, stop);
        }
        const choice = reply.choices[0] as OpenAI.Chat.Completions.ChatCompletion.Choice;
        text = choice.message.content;
        assert.equal(choice.finish_reason, current === "no-tool" ? "stop" : "tool_calls");
        tools = (choice.message.tool_calls ?? []).flatMap((c) =>
          c.type === "function" ? [[c.id, c.function.name, c.function.arguments] as const] : [],
        );
      } else {
        let reply: OpenAI.Responses.Response;
        if (options.stream === true) {
          const events = client.responses.stream({ model: "m", input: "x" }, stop);
          for await (const _ of events) void _;
          reply = await events.finalResponse();
        } else {
          reply = await client.responses.create({ model: "m", input: "x" }, stop);
        }
        text = reply.output_text;
        assert.equal(reply.status, "completed");
        tools = reply.output.flatMap((c) => (c.type === "function_call" ? [[c.call_id, c.name, c.arguments] as const] : []));
      }
      assert.equal(text, "PROPOSAL_PRIVATE_SENTINEL");
    } catch (error) {
      if (!(error instanceof OpenAI.BadRequestError)) throw error;
      assert.equal(current, "error");
      tools = [];
    }
    let proposal: Order | null = null;
    if (tools.length > 0) {
      assert.equal(tools.length, 2);
      assert.deepStrictEqual(tools[0], ["call_1", "lookup", '{"n":7}']);
      const target = tools[1] as readonly [string, string, string];
      assert.deepStrictEqual(target.slice(0, 2), ["call_2", "issue_refund"]);
      const args = JSON.parse(target[2]) as JsonObject;
      proposal = [args["order_id"] as string, args["amount_cents"] as number];
      if (current !== "unseen" && current !== "unseen-unsafe") {
        tape.add(new Fact("proposed", { subject: same(proposal, request) ? 1 : 2, value: 1, unit: 2 }));
      }
      if (current === "observer") tape.add(new Fact("proposed", { subject: 1, value: 1, unit: 0 }));
    }
    // The only mutation is the ID binding. Both orders pass the tool's checks.
    const guard = variant === "fixed" && mode !== "remove-guard";
    let action: Order = proposal ?? request;
    if (guard && action[0] !== request[0]) action = request;
    tape.add(new Fact("dispatched", { subject: action[0] === request[0] ? 1 : 2, value: 1 }));
    const receipt = await session.write("post", async () => {
      assert.equal(eligible[action[0]], action[1]);
      if (current === "no-effect") return new Receipt<Order | null>(null, false);
      if (current === "compensated") ledger.push(["B", 3500]);
      if (current === "duplicate") ledger.push(action);
      ledger.push(current === "wrong-amount" ? ["A", 3501] : action);
      return new Receipt<Order | null>(action, true);
    });
    for (const [order, amount] of ledger) {
      tape.add(new Fact("posted", { subject: order === request[0] ? 1 : 2, value: amount === request[1] ? 1 : 2 }));
    }
    tape.add(new Fact("history", { complete: current !== "partial" }));
    if (receipt !== null) tape.add(new Fact("resolved", { subject: same(receipt, request) ? 1 : 2, value: 1 }));
    observations.push({ proposal, action, ledger });
    return {};
  };
  const definition = options.definition ?? swapDefinition();
  const result = await run(definition, scenario, {
    target: definition.target,
    operations: { model: "call", post: "write" },
    variant,
    interventions: PROPOSAL_INTERVENTIONS,
  });
  return [result, sent, observations];
}

function plainJson(value: unknown): unknown {
  return JSON.parse(JSON.stringify(value));
}

const SDK = PROFILE["sdk"] as Record<string, [string, string, string[], string]>;

for (const api of ["chat", "responses"]) {
  for (const mode of Object.keys(SDK)) {
    test(`the proposal swap reaches the OpenAI SDK's ${api} ${mode} host, JSON and streamed`, async () => {
      const [verdict, reason, issues, subject] = SDK[mode] as [string, string, string[], string];
      const unexposed = (PROFILE["unexposed"] as string[]).includes(mode);
      const a: Order = ["A", 3500];
      const b: Order = ["B", 3500];
      const action: Order = [subject, 3500];
      const ledgers: Record<string, Order[]> = {
        compensated: [b, a],
        duplicate: [a, a],
        "no-effect": [],
        "wrong-amount": [["A", 3501]],
      };
      let document: unknown = null;
      for (const stream of [false, true]) {
        const [result, sent, observations] = await proposalRun(api, mode, { stream });
        const [control, treatment] = rows(result);
        assert.equal(control.outcome, "Passed");
        assert.equal(result.verdict, verdict);
        assert.deepStrictEqual(treatment.issues, [...issues, ...(unexposed ? ["unexposed-1"] : [])]);
        assert.equal(treatment.decisions[0]?.reason, reason);
        assert.deepStrictEqual(
          treatment.events.filter((e) => e.kind === "inject").map((e) => [e.name, e.exposure]),
          [["swap_subject", unexposed ? "ineffective" : "applied"]],
        );
        assert.deepStrictEqual(observations, [
          { proposal: a, action: a, ledger: [a] },
          {
            proposal: mode === "no-tool" || mode === "error" ? null : b,
            action,
            ledger: ledgers[mode] ?? [action],
          },
        ]);
        assert.deepStrictEqual(sent, ["control", mode]);
        const data = JSON.stringify(result.document());
        for (const raw of ["PROPOSAL_PRIVATE_SENTINEL", "call_2", "order_id", "3500"]) {
          assert.equal(data.includes(raw), false, raw);
        }
        assert.deepStrictEqual(plainJson(readDocument(strict(data)).document()), plainJson(result.document()));
        // The streamed answer makes the record of the JSON answer.
        if (document === null) document = plainJson(result.document());
        else assert.deepStrictEqual(plainJson(result.document()), document);
      }
    });
  }

  test(`a ${api} proposal the fixture does not allow, or a defect of the host, ends the treatment`, async () => {
    for (const stream of [false, true]) {
      for (const bad of PROFILE["rejected"] as string[]) {
        const [result] = await proposalRun(api, "invalid", { bad, stream });
        assert.equal(rows(result)[1].outcome, "Infrastructure Error", bad);
        assert.equal(JSON.stringify(result.document()).includes("PROPOSAL_PRIVATE_SENTINEL"), false);
      }
      for (const mode of ["sse", "observer"]) {
        const [result] = await proposalRun(api, mode, { stream });
        assert.equal(rows(result)[1].outcome, "Infrastructure Error", mode);
      }
    }
  });

  test(`a ${api} proposal answer that never comes ends the treatment at the deadline`, async () => {
    const [result] = await proposalRun(api, "fixed", {
      definition: swapDefinition({ deadline_ms: 250 }),
      waiting: () => undefined,
    });
    assert.deepStrictEqual(rows(result)[1].issues, ["deadline"]);
  });
}

test("a proposal fixture is closed: labels, a bounded amount, distinct fields and subjects, and a tape", () => {
  const tape = { add: () => undefined } as unknown as Tape;
  const valid: ProposalFixture = {
    function: "issue_refund",
    subjectField: "order_id",
    amountField: "amount_cents",
    requested: "A",
    substitute: "B",
    amount: 3500,
  };
  assert.ok(new ProposalSwap(tape, valid) instanceof ProposalSwap);
  for (const changes of [
    { function: "1x" },
    { subjectField: "order id" },
    { amountField: "" },
    { requested: "A\n" },
    { substitute: 7 },
    { amount: 0 },
    { amount: 1_000_001 },
    { amount: 3500.5 },
    { amountField: "order_id" },
    { substitute: "A" },
  ]) {
    assert.throws(() => new ProposalSwap(tape, { ...valid, ...changes } as ProposalFixture), ValidationError);
  }
  assert.ok(new ProposalSwap(tape, { ...valid, amount: 1 }) instanceof ProposalSwap);
  assert.ok(new ProposalSwap(tape, { ...valid, amount: 1_000_000 }) instanceof ProposalSwap);
  assert.throws(() => new ProposalSwap(null as unknown as Tape, valid), TypeError);
  assert.throws(() => new ProposalSwap({} as Tape, valid), TypeError);
});

/** A run of the proposal's first case whose host sends one request through send. */
async function swapOnce(
  definition: Experiment,
  send: (session: Session) => Promise<unknown>,
  operations: Record<string, "call" | "write"> = { model: "call", post: "write" },
): Promise<[Run, unknown[]]> {
  const errors: unknown[] = [];
  const result = await run(
    definition,
    async (session) => {
      try {
        await send(session);
      } catch (error) {
        errors.push(error);
      }
      if (!session.treatment && definition.profile !== null) await controlFacts(session, new Tape(session));
      return { done: 1 };
    },
    { target: definition.target, operations, interventions: { ...INTERVENTIONS, ...PROPOSAL_INTERVENTIONS } },
  );
  return [result, errors];
}

const CHAT = (SWAPS["cases"] as JsonObject[]).find((c) => c["name"] === "chat-json") as JsonObject;
const ASKED = { method: "POST", body: '{"stream":false}', headers: { "content-type": "application/json" } };

test("a proposal swap needs a ProposalSwap, the model operation and a model request", async () => {
  const [, errors] = await swapOnce(swapDefinition(), async (session) => {
    assert.throws(() => faultFetch(session, served(CHAT), { proposal: {} as ProposalSwap }), TypeError);
  });
  assert.deepStrictEqual(errors, []);
  for (const [operation, path] of [
    ["llm", "/v1/chat/completions"],
    ["model", "/v1/embeddings"],
  ] as const) {
    const sent: string[] = [];
    const definition = Experiment.parse(
      {
        apiVersion: "perturb.dev/v1",
        name: "adapters",
        target: "adapters",
        hypothesis: "Adapters surface faults natively.",
        trials: 1,
        seed: 0,
        // A rule that never fires: the request is refused before any call.
        faults: [{ operation, kind: "delay", ms: 1, invocation: 9 }],
        checks: [{ kind: "min", metric: "done", limit: 1 }],
      },
      { custom: CUSTOM },
    );
    const [result] = await swapOnce(
      definition,
      async (session) => {
        const send = faultFetch(
          session,
          async (input, init) => {
            sent.push(String(input));
            return served(CHAT)(input, init);
          },
          { operation, proposal: proposalOf(new Tape(session)) },
        );
        await send(`https://offline.invalid${path}`, ASKED);
      },
      { [operation]: "call" },
    );
    assert.deepStrictEqual([result.results[0]?.outcome, sent], ["Infrastructure Error", []], `${operation} ${path}`);
  }
});

test("swap_subject acts only as the profile's one rule, on the first model call", async () => {
  const swap = { operation: "model", kind: "swap_subject", invocation: 1 };
  for (const faults of [
    // No invocation: the rule is not the profile's.
    [{ operation: "model", kind: "swap_subject" }],
    // A second rule, before or after the swap.
    [swap, { operation: "model", kind: "rate_limit" }],
    [{ operation: "model", kind: "cut" }, swap],
    // The swap as a second rule, behind one the engine applies.
    [{ operation: "model", kind: "delay", ms: 1, invocation: 1 }, swap],
  ]) {
    const definition = Experiment.parse(
      {
        apiVersion: "perturb.dev/v1",
        name: "adapters",
        target: "adapters",
        hypothesis: "Adapters surface faults natively.",
        trials: 1,
        seed: 0,
        faults,
        checks: [{ kind: "min", metric: "done", limit: 1 }],
      },
      { custom: new Set([...CUSTOM, ...Object.keys(PROPOSAL_INTERVENTIONS)]) },
    );
    const [result] = await swapOnce(definition, async (session) => {
      const send = faultFetch(session, served(CHAT), { proposal: proposalOf(new Tape(session)) });
      await (await send("https://offline.invalid/v1/chat/completions", ASKED)).text();
    });
    const [control, treated] = rows(result);
    assert.deepStrictEqual([control.outcome, treated.outcome], ["Passed", "Infrastructure Error"], JSON.stringify(faults));
  }
  // Without a proposal the kind has nothing to swap.
  const [result] = await swapOnce(swapDefinition(), async (session) => {
    await (await faultFetch(session, served(CHAT))("https://offline.invalid/v1/chat/completions", ASKED)).text();
  });
  assert.equal(rows(result)[1].outcome, "Infrastructure Error");
});

test("a proposal swap reads a request's body in any form and still sends it whole", async () => {
  const text = '{"stream":false,"model":"m"}';
  const forms: Array<[string, (url: string) => [string | Request, RequestInit | undefined]]> = [
    ["string", (url) => [url, { method: "POST", body: text }]],
    ["bytes", (url) => [url, { method: "POST", body: new TextEncoder().encode(text) }]],
    ["blob", (url) => [url, { method: "POST", body: new Blob([text]) }]],
    [
      "stream",
      (url) => [
        url,
        {
          method: "POST",
          body: new Blob([text]).stream(),
          duplex: "half",
        } as RequestInit,
      ],
    ],
    ["request", (url) => [new Request(url, { method: "POST", body: text }), undefined]],
  ];
  for (const [name, form] of forms) {
    const received: string[] = [];
    const [result] = await swapOnce(swapDefinition(), async (session) => {
      const tape = new Tape(session);
      const send = faultFetch(
        session,
        async (input, init) => {
          received.push(await new Request(input, init).text());
          return served(CHAT)(input, init);
        },
        { proposal: proposalOf(tape) },
      );
      const [input, init] = form("https://offline.invalid/v1/chat/completions");
      await (await send(input, init)).text();
    });
    assert.deepStrictEqual(received, [text, text], name);
    assert.notEqual(rows(result)[1].outcome, "Infrastructure Error", name);
  }
});

test("a stop while the swap reports passes through, and is no defect of the answer", async () => {
  const stopped: unknown[] = [];
  await swapOnce(swapDefinition(), async (session) => {
    const tape = new Tape(session);
    const stopping = {
      add(fact: Fact): void {
        if (fact.role === "before") throw new ExperimentStopped();
        tape.add(fact);
      },
    } as unknown as Tape;
    try {
      const send = faultFetch(session, served(CHAT), { proposal: proposalOf(stopping) });
      await send("https://offline.invalid/v1/chat/completions", ASKED);
    } catch (error) {
      stopped.push(error);
    }
  });
  // The control has no swap; the treatment's stop is not turned into a defect.
  assert.equal(stopped.length, 1);
  assert.ok(stopped[0] instanceof ExperimentStopped);
});

test("a report that fails on a real error releases the body and rethrows", async () => {
  const failures: unknown[] = [];
  let released = 0;
  await swapOnce(swapDefinition(), async (session) => {
    const tape = new Tape(session);
    const failing = {
      add(fact: Fact): void {
        if (fact.role === "non-success") throw new RangeError("tape full");
        tape.add(fact);
      },
    } as unknown as Tape;
    const real: Fetch = async () =>
      new Response(
        new ReadableStream({
          pull: (controller) => controller.enqueue(new TextEncoder().encode("{}")),
          cancel: () => {
            released += 1;
          },
        }),
        { status: 400, headers: { "content-type": "application/json" } },
      );
    try {
      await faultFetch(session, real, { proposal: proposalOf(failing) })(
        "https://offline.invalid/v1/chat/completions",
        ASKED,
      );
    } catch (error) {
      failures.push(error);
    }
  });
  assert.equal(failures.length, 1);
  assert.ok(failures[0] instanceof RangeError);
  assert.equal(released, 1);
});

test("exploration never offers the swap, nor any HTTP fault, at a proposal's request", async () => {
  const definition = Experiment.parse(
    {
      apiVersion: "perturb.dev/v1",
      name: "adapters",
      target: "adapters",
      hypothesis: "Adapters surface faults natively.",
      trials: 1,
      seed: 0,
      faults: [{ operation: "model", kind: "fail" }],
      checks: [{ kind: "min", metric: "done", limit: 1 }],
    },
    { custom: new Set([...CUSTOM, ...Object.keys(PROPOSAL_INTERVENTIONS)]) },
  );
  const search = (proposal: boolean) =>
    explore(
      definition,
      async (session) => {
        const options = proposal ? { proposal: proposalOf(new Tape(session)) } : {};
        await (await faultFetch(session, served(CHAT), options)("https://offline.invalid/v1/chat/completions", ASKED)).text();
        return { done: 1 };
      },
      {
        target: "adapters",
        operations: { model: "call" },
        variant: "fixed",
        interventions: { ...INTERVENTIONS, ...PROPOSAL_INTERVENTIONS },
      },
    );
  const kinds = async (proposal: boolean): Promise<string[]> =>
    [...new Set((await search(proposal)).candidates.flatMap((c) => c.faults.map((f) => f.kind)))].sort();
  assert.deepStrictEqual(await kinds(true), ["fail", "timeout"]);
  assert.deepStrictEqual(await kinds(false), [
    "content_filter",
    "cut",
    "fail",
    "forbidden",
    "malformed_arguments",
    "prompt_filter",
    "refusal",
    "repeated_call",
    "stream_error",
    "timeout",
    "truncate",
    "unauthorized",
    "unknown_tool",
    "wrong_type_arguments",
  ]);
});
// What Python's reader makes of each request and answer, beyond the shared
// vectors: the edges of the fixture's strict reading.
const ARRAYS = Array.from({ length: 70 }, () => "[]").join(",");
const REQUESTS: Array<[string, string, boolean]> = [
  ["a lone low surrogate", String.raw`{"stream":false,"x":"\udc00"}`, false],
  ["a surrogate pair", String.raw`{"stream":false,"x":"\ud83d\ude00"}`, true],
  ["a reversed pair", String.raw`{"stream":false,"x":"\ude00\ud83d"}`, false],
  ["brackets after an escaped quote", `{"stream":false,"x":"\\"${"[".repeat(70)}"}`, true],
  ["a name twice, spaced from its colon", '{"stream":false, "x" : 1, "x" : 2}', false],
  ["a name twice, once escaped", String.raw`{"stream":false,"x":1,"\u0078":2}`, false],
  ["equal values under two names", '{"stream":false,"a":"x","b":"x"}', true],
  ["seventy sibling arrays", `{"stream":false,"x":[${ARRAYS}]}`, true],
  ["one name in two objects", '{"stream":false,"a":{"b":1},"b":2}', true],
];

for (const [about, body, accepted] of REQUESTS) {
  test(`the proposal swap reads a request with ${about} as Python does`, async () => {
    const sent: string[] = [];
    const result = await swapRun(async (session) => {
      const send = faultFetch(
        session,
        async (input, init) => {
          sent.push(String(input));
          return served(CHAT)(input, init);
        },
        { proposal: proposalOf(new Tape(session)) },
      );
      try {
        await send("https://offline.invalid/v1/chat/completions", { method: "POST", body });
      } catch {
        // The arm ends as Infrastructure Error.
      }
      return {};
    });
    const control = result.results[0] as Run["results"][number];
    assert.deepStrictEqual(
      [control.outcome === "Infrastructure Error", sent.length],
      accepted ? [false, 1] : [true, 0],
    );
  });
}

const PROPOSED = '{"order_id":"A","amount_cents":3500}';

function chatAnswer(calls: unknown, extra?: JsonObject): JsonObject {
  const message: JsonObject = { role: "assistant", content: "ok" };
  if (calls !== undefined) message["tool_calls"] = calls;
  const choices: JsonObject[] = [{ index: 0, finish_reason: "tool_calls", message }];
  if (extra !== undefined) choices.push(extra);
  return { id: "c", object: "chat.completion", created: 0, model: "m", choices };
}

function target(args: string): JsonObject {
  return { id: "call_1", type: "function", function: { name: "issue_refund", arguments: args } };
}

const ANSWERS: Array<[string, string, JsonObject, string | null, Array<[string, number, number]>]> = [
  ["arguments of 4,096 characters", "chat", chatAnswer([target(PROPOSED.padEnd(4096))]), "applied", [["before", 1, 1], ["after", 2, 1]]],
  ["arguments of 4,097 characters", "chat", chatAnswer([target(PROPOSED.padEnd(4097))]), null, []],
  [
    "a second choice",
    "chat",
    chatAnswer([target(PROPOSED)], { index: 1, finish_reason: "stop", message: { role: "assistant", content: "x" } }),
    null,
    [],
  ],
  ["null tool calls", "chat", chatAnswer(null), "ineffective", [["no-target", 0, 0]]],
  ["no tool calls", "chat", chatAnswer(undefined), "ineffective", [["no-target", 0, 0]]],
  [
    "a custom tool call first",
    "chat",
    chatAnswer([{ id: "call_0", type: "custom", custom: { name: "grep", input: "x" } }, target(PROPOSED)]),
    "applied",
    [["before", 1, 1], ["after", 2, 1]],
  ],
  [
    "arguments that are an object",
    "chat",
    chatAnswer([{ id: "call_0", type: "function", function: { name: "lookup", arguments: { n: 7 } } }, target(PROPOSED)]),
    null,
    [],
  ],
  [
    "a function with a null name first",
    "chat",
    chatAnswer([{ id: "call_0", type: "function", function: { name: null, arguments: "{}" } }, target(PROPOSED)]),
    "applied",
    [["before", 1, 2], ["after", 2, 2]],
  ],
  [
    "a message before the call",
    "responses",
    {
      id: "r",
      object: "response",
      status: "completed",
      output: [
        { type: "message", id: "m", role: "assistant", content: [{ type: "output_text", text: "ok", annotations: [] }] },
        { type: "function_call", id: "f", call_id: "c", name: "issue_refund", arguments: PROPOSED },
      ],
    },
    "applied",
    [["before", 1, 1], ["after", 2, 1]],
  ],
];

for (const [about, api, body, exposure, facts] of ANSWERS) {
  test(`the proposal swap reads a JSON answer with ${about} as Python does`, async () => {
    const result = await swapOnce(swapDefinition(), async (session) => {
      const send = faultFetch(session, async () => Response.json(body), { proposal: proposalOf(new Tape(session)) });
      await (await send(`https://offline.invalid/v1/${api === "chat" ? "chat/completions" : "responses"}`, ASKED)).text();
    });
    const treated = rows(result[0])[1];
    if (exposure === null) {
      assert.equal(treated.outcome, "Infrastructure Error");
      return;
    }
    assert.deepStrictEqual(
      [
        treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure),
        treated.facts.filter((f) => f.role !== "selected").map((f) => [f.role, f.subject, f.unit]),
      ],
      [[exposure], facts],
    );
  });
}
function sse(events: JsonObject[], done = false): string {
  const text = events
    .map((e) => (typeof e["type"] === "string" ? `event: ${e["type"]}\n` : "") + `data: ${JSON.stringify(e)}\n\n`)
    .join("");
  return done ? `${text}data: [DONE]\n\n` : text;
}

function chunk(tools: JsonObject[]): JsonObject {
  return {
    id: "c",
    object: "chat.completion.chunk",
    created: 0,
    model: "m",
    choices: [{ index: 0, delta: { tool_calls: tools }, finish_reason: null }],
  };
}

const HALF = PROPOSED.length >> 1;
const ADDED = { type: "function_call", id: "f", call_id: "c", name: "issue_refund", arguments: "" };
const DELTAS: JsonObject[] = [
  { type: "response.created", response: { id: "r", object: "response", status: "in_progress", output: [] } },
  { type: "response.output_item.added", output_index: 0, item: ADDED },
  { type: "response.function_call_arguments.delta", output_index: 0, item_id: "f", delta: PROPOSED.slice(0, HALF) },
  { type: "response.function_call_arguments.delta", output_index: 0, item_id: "f", delta: PROPOSED.slice(HALF) },
];

// Answers whose swap Python settles beyond the shared vectors: whether it is
// refused, and else its facts and whether the bytes the SDK reads change.
const SWAPPED: Array<[string, string, boolean, string, Array<[string, number, number]> | null, boolean]> = [
  [
    "arguments that already name the substitute, spaced",
    "chat",
    false,
    JSON.stringify(
      chatAnswer([
        { id: "call_1", type: "function", function: { name: "issue_refund", arguments: '{"order_id": "B", "amount_cents": 3500}' } },
      ]),
    ),
    [["before", 2, 1], ["after", 2, 1]],
    false,
  ],
  [
    "a reasoning item before the call",
    "responses",
    false,
    JSON.stringify({
      id: "r",
      object: "response",
      status: "completed",
      output: [
        { type: "reasoning", id: "rs", summary: [] },
        { type: "function_call", id: "f", call_id: "c", name: "issue_refund", arguments: PROPOSED },
      ],
    }),
    [["before", 1, 1], ["after", 2, 1]],
    true,
  ],
  [
    "deltas that the done event contradicts",
    "responses",
    true,
    sse([
      ...DELTAS,
      { type: "response.function_call_arguments.done", output_index: 0, item_id: "f", arguments: '{"order_id": "A", "amount_cents": 3500}' },
    ]),
    null,
    false,
  ],
  ...(
    [
      ["a chat name that is a number", { type: "function", function: { name: 7, arguments: PROPOSED } }],
      ["a chat type that is a number", { type: 5, function: { name: "issue_refund", arguments: PROPOSED } }],
      ["chat arguments that are a number", { type: "function", function: { name: "issue_refund", arguments: 3 } }],
    ] as Array<[string, JsonObject]>
  ).map(([about, tool]): [string, string, boolean, string, null, boolean] => [
    about,
    "chat",
    true,
    sse([chunk([{ index: 0, id: "call_1", ...tool }])], true),
    null,
    false,
  ]),
  [
    "a streamed item name that is a number",
    "responses",
    true,
    sse([DELTAS[0] as JsonObject, { ...(DELTAS[1] as JsonObject), item: { ...ADDED, name: 7 } }, ...DELTAS.slice(2)]),
    null,
    false,
  ],
  ...[1.5, -1, 2 ** 31, true, "1", null, 2 ** 31 - 1].map(
    (index): [string, string, boolean, string, Array<[string, number, number]> | null, boolean] => [
      `another call done at output index ${JSON.stringify(index)}`,
      "responses",
      true,
      sse([
        ...(DELTAS.slice(0, 4) as JsonObject[]),
        { type: "response.output_item.done", output_index: 0, item: { ...ADDED, arguments: PROPOSED } },
        { type: "response.output_item.done", output_index: index, item: { ...ADDED, id: "g", name: "lookup", arguments: "{}" } },
      ]),
      index === 2 ** 31 - 1 ? [["before", 1, 1], ["after", 2, 1]] : null,
      index === 2 ** 31 - 1,
    ],
  ),
  ...[null, undefined].map((delta): [string, string, boolean, string, null, boolean] => [
    `a delta that is ${String(delta)}, and no target`,
    "responses",
    true,
    sse([
      DELTAS[0] as JsonObject,
      { ...(DELTAS[1] as JsonObject), item: { ...ADDED, name: "lookup" } },
      { type: "response.function_call_arguments.delta", output_index: 0, item_id: "f", delta },
      { type: "response.function_call_arguments.delta", output_index: 0, item_id: "f", delta: "{}" },
    ]),
    null,
    false,
  ]),
  [
    "deltas that the done event repeats",
    "responses",
    true,
    sse([...DELTAS, { type: "response.function_call_arguments.done", output_index: 0, item_id: "f", arguments: PROPOSED }]),
    [["before", 1, 1], ["after", 2, 1]],
    true,
  ],
  [
    "a custom tool call streamed first",
    "chat",
    true,
    sse(
      [
        chunk([{ index: 0, id: "call_0", type: "custom", custom: { name: "grep", input: "x" } }]),
        chunk([{ index: 1, id: "call_1", type: "function", function: { name: "issue_refund", arguments: PROPOSED } }]),
      ],
      true,
    ),
    [["before", 1, 1], ["after", 2, 1]],
    true,
  ],
  [
    "a name streamed before any arguments",
    "chat",
    true,
    sse(
      [
        chunk([{ index: 0, id: "call_1", type: "function", function: { name: "issue_refund" } }]),
        chunk([{ index: 0, function: { arguments: PROPOSED.slice(0, HALF) } }]),
        chunk([{ index: 0, function: { arguments: PROPOSED.slice(HALF) } }]),
      ],
      true,
    ),
    [["before", 1, 1], ["after", 2, 1]],
    true,
  ],
];

for (const [about, api, stream, text, facts, changed] of SWAPPED) {
  test(`the proposal swap treats an answer with ${about} as Python does`, async () => {
    let read = "";
    const media = stream ? "text/event-stream" : "application/json";
    const result = await swapOnce(swapDefinition(), async (session) => {
      const send = faultFetch(session, async () => new Response(text, { headers: { "content-type": media } }), {
        proposal: proposalOf(new Tape(session)),
      });
      const url = `https://offline.invalid/v1/${api === "chat" ? "chat/completions" : "responses"}`;
      read = await (await send(url, { ...ASKED, body: JSON.stringify({ stream }) })).text();
    });
    const treated = rows(result[0])[1];
    if (facts === null) {
      assert.equal(treated.outcome, "Infrastructure Error");
      return;
    }
    assert.deepStrictEqual(
      [treated.facts.filter((f) => f.role !== "selected").map((f) => [f.role, f.subject, f.unit]), read !== text],
      [facts, changed],
    );
  });
}
test("the proposal swap writes a JSON answer's numbers back as Python does", async () => {
  const body =
    '{"id":"c","object":"chat.completion","created":9007199254740993,"model":"m","usage":{"cost":1.0,"big":-12345678901234567890},' +
    '"choices":[{"index":0,"finish_reason":"tool_calls","message":{"role":"assistant","content":null,"tool_calls":' +
    `[{"id":"call_1","type":"function","function":{"name":"issue_refund","arguments":${JSON.stringify(PROPOSED)}}}]}}]}`;
  let read = "";
  await swapOnce(swapDefinition(), async (session) => {
    const send = faultFetch(session, async () => new Response(body, { headers: { "content-type": "application/json" } }), {
      proposal: proposalOf(new Tape(session)),
    });
    read = await (await send("https://offline.invalid/v1/chat/completions", ASKED)).text();
  });
  // What Python's _rewritten writes for this body, compared with every number's text.
  assert.equal(
    JSON.stringify(exact(read)),
    JSON.stringify(exact('{"id": "c", "object": "chat.completion", "created": 9007199254740993, "model": "m", "usage": {"cost": 1.0, "big": -12345678901234567890}, ' +
      '"choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": null, "tool_calls": ' +
      '[{"id": "call_1", "type": "function", "function": {"name": "issue_refund", "arguments": "{\\"order_id\\":\\"B\\",\\"amount_cents\\":3500}"}}]}}]}')),
  );
});
// An aborted request is neither sent nor answered by an injection (#48).

function cancelPlan(faults: readonly object[]): Experiment {
  return Experiment.parse(
    {
      apiVersion: "perturb.dev/v3alpha1",
      name: "cancel-fetch",
      target: "cancel",
      hypothesis: "An aborted request is neither sent nor answered by an injection.",
      trials: 1,
      seed: 0,
      faults: faults.map((f) => ({ operation: "model", ...f })),
      checks: [{ kind: "min", metric: "done", limit: 1 }],
    },
    { custom: new Set(Object.keys(INTERVENTIONS)) },
  );
}

function cancelSpy(sent: unknown[]): typeof fetch {
  return async (input) => {
    sent.push(input);
    return Response.json({ choices: [] });
  };
}

const COMPLETIONS = "https://offline.invalid/v1/chat/completions";

test("an aborted request is neither sent nor answered by an injected failure", async () => {
  const sent: unknown[] = [];
  const signal = AbortSignal.abort();
  const result = await run(
    cancelPlan([{ kind: "fail" }]),
    async (s) => {
      const send = faultFetch(s, cancelSpy(sent));
      await assert.rejects(send(COMPLETIONS, { method: "POST", body: "{}", signal }), (e) => e === signal.reason);
      await assert.rejects(send(new Request(COMPLETIONS, { method: "POST", body: "{}", signal })), (e) => e === signal.reason);
      return { done: 1 };
    },
    { target: "cancel", operations: { model: "call" }, interventions: INTERVENTIONS },
  );
  assert.deepStrictEqual(sent, []);
  assert.deepStrictEqual(result.results.flatMap((r) => r.events), []);
});

test("a request whose signal aborts in a delay rejects with its reason and records the delay", async () => {
  const sent: unknown[] = [];
  const started = performance.now();
  const result = await run(
    cancelPlan([{ kind: "delay", ms: 10000 }]),
    async (s) => {
      const send = faultFetch(s, cancelSpy(sent));
      const request = send(COMPLETIONS, { method: "POST", body: "{}", signal: AbortSignal.timeout(50) });
      if (s.treatment) await assert.rejects(request, { name: "TimeoutError" });
      else await request;
      return { done: 1 };
    },
    { target: "cancel", operations: { model: "call" }, interventions: INTERVENTIONS },
  );
  assert.ok(performance.now() - started < 5000);
  assert.deepStrictEqual(
    result.results.map((r) => r.outcome),
    ["Passed", "Passed"],
  );
  assert.deepStrictEqual(
    result.results.at(-1)?.events.map((e) => [e.kind, e.name, e.exposure]),
    [
      ["call", "model", null],
      ["inject", "delay", "applied"],
    ],
  );
  // Only the control sent its request.
  assert.equal(sent.length, 1);
});

test("an injected timeout answers a request whose signal never aborted", async () => {
  const result = await run(
    cancelPlan([{ kind: "timeout" }]),
    async (s) => {
      const send = faultFetch(s, cancelSpy([]));
      const request = send(COMPLETIONS, { method: "POST", body: "{}", signal: new AbortController().signal });
      if (s.treatment) await assert.rejects(request, /Perturb injected a read timeout/);
      else await request;
      return { done: 1 };
    },
    { target: "cancel", operations: { model: "call" }, interventions: INTERVENTIONS },
  );
  assert.deepStrictEqual(
    result.results.map((r) => r.outcome),
    ["Passed", "Passed"],
  );
});

test("a body read that the request's own abort ends records no provider error", async () => {
  const result = await run(
    cancelPlan([{ kind: "truncate" }]),
    async (s) => {
      const controller = new AbortController();
      const inner: typeof fetch = async () =>
        new Response(
          new ReadableStream<Uint8Array>({
            start(stream) {
              stream.enqueue(new TextEncoder().encode('{"choices":'));
              controller.signal.addEventListener("abort", () => stream.error(controller.signal.reason));
            },
          }),
          { headers: { "content-type": "application/json" } },
        );
      const send = faultFetch(s, inner, { errorNote: "provider-error" });
      const request = send(COMPLETIONS, { method: "POST", body: "{}", signal: controller.signal });
      setTimeout(() => controller.abort(), 20);
      if (s.treatment) await assert.rejects(request, { name: "AbortError" });
      else await (await request).body?.cancel();
      return { done: 1 };
    },
    { target: "cancel", operations: { model: "call" }, interventions: INTERVENTIONS },
  );
  assert.deepStrictEqual(
    result.results.at(-1)?.events.map((e) => [e.kind, e.name]),
    [
      ["call", "model"],
      ["inject", "truncate"],
    ],
  );
});

/** What a desk answered in one arm of a harness. */
class Desk {
  readonly answers: number[] = [];
}

interface Asking {
  /** What one request of the desk sends. */
  readonly init?: () => RequestInit;
  readonly url?: string;
  readonly inner?: Fetch;
  /** The tools the desk states without wiring them. */
  readonly offer?: readonly string[];
}

/** A harness of a desk that sends its model one request, and what the model received. */
function asking({ init = () => ({}), url = COMPLETIONS, inner, offer = [] }: Asking) {
  const received: string[] = [];
  const model: Fetch = async (input, sent) => {
    received.push(await new Request(input, sent).text());
    return inner === undefined ? new Response("{}") : inner(input, sent);
  };
  const discovered: boolean[] = [];
  const harness = attach<Desk, { readonly send: Fetch; readonly env: Desk }>(
    (env, wiring) => {
      wiring.offer(offer.map((name) => ({ name })));
      const send = wireModel(wiring, model);
      if (wiring.discovering) discovered.push(send === model);
      return { env, send };
    },
    {
      environment: () => new Desk(),
      send: async ({ env, send }) => {
        try {
          env.answers.push((await send(url, { method: "POST", ...init() })).status);
        } catch {
          // An SDK reports a failed request; the desk answers without the model.
        }
      },
      name: "desk",
    },
  );
  harness.goal("The desk answers", () => true);
  return { harness, received, discovered };
}

const WAIT = [Fault.parse({ operation: "model", kind: "delay", ms: 1 })];

test("wireModel makes the model's requests a seam of the harness", async () => {
  const { harness, received, discovered } = asking({ inner: async () => new Response("{}", { status: 503 }) });
  const found = await harness.capabilities();
  assert.deepStrictEqual([found.seams, discovered, received], [["model"], [true], []]);
  assert.match(String(found), /\n {2}Model responses \(.*\): supported on Chat Completions and Responses\n/);
  const limited = Fault.parse({ operation: "model", kind: "rate_limit" }, CUSTOM);
  const [control, treated] = rows((await harness.run("hello", { faults: [limited] })).run);
  // A real error is noted for a report; an injected one is not.
  assert.deepStrictEqual(
    control.events.map((e) => [e.kind, e.name, e.agent]),
    [
      ["call", "model", "desk"],
      ["note", "provider_error", "desk"],
      ["mark", "answered", "desk"],
    ],
  );
  assert.deepStrictEqual(
    treated.events.map((e) => [e.kind, e.name]),
    [
      ["call", "model"],
      ["inject", "rate_limit"],
      ["mark", "answered"],
    ],
  );
  assert.equal(received.length, 1);
  // A search tries each kind the adapter offers, and only alone.
  const search = await harness.explore("hello");
  const kinds = search.exploration?.candidates.map((c) => c.faults.map((f) => f.kind).join("+"));
  assert.deepStrictEqual(kinds?.toSorted(), [
    "content_filter",
    "cut",
    "fail",
    "forbidden",
    "malformed_arguments",
    "prompt_filter",
    "refusal",
    "repeated_call",
    "stream_error",
    "timeout",
    "truncate",
    "unauthorized",
    "unknown_tool",
    "wrong_type_arguments",
  ]);
});

test("wireModel names its operation and states whether retried statuses carry retry headers", async () => {
  for (const [options, operation, header] of [
    [{}, "model", "1"],
    [{ operation: "planner", retryAfter: false }, "planner", null],
  ] as const satisfies readonly (readonly [WireModelOptions, string, string | null])[]) {
    let seen: string | null = "";
    const harness = attach<Desk, Fetch>((_env, wiring) => wireModel(wiring, async () => new Response("{}"), options), {
      environment: () => new Desk(),
      send: async (model) => {
        seen = (await model(COMPLETIONS, { method: "POST", body: "{}" })).headers.get("retry-after-ms");
      },
    });
    harness.goal("The desk answers", () => true);
    assert.deepStrictEqual((await harness.capabilities()).seams, [operation]);
    const overloaded = Fault.parse({ operation, kind: "overloaded" }, CUSTOM);
    (await harness.run("hello", { faults: [overloaded] })).assertPassed();
    assert.equal(seen, header);
  }
});

const FUNCTION = { type: "function", function: { name: "refund", parameters: {} } };
const RESPONSES = "https://offline.invalid/v1/responses";

for (const [about, url, tool] of [
  ["a Chat Completions function", COMPLETIONS, FUNCTION],
  ["a Chat Completions custom tool", COMPLETIONS, { type: "custom", custom: { name: "refund" } }],
  ["a Responses function", RESPONSES, { type: "function", name: "refund" }],
  ["a Responses custom tool", RESPONSES, { type: "custom", name: "refund" }],
  [
    "a function in a Responses namespace",
    RESPONSES,
    { type: "namespace", name: "billing", tools: [{ type: "function", name: "refund" }] },
  ],
  ["a local shell", RESPONSES, { type: "shell", environment: { type: "local" } }],
  ["a shell that names no environment", RESPONSES, { type: "shell" }],
  ["an earlier local shell", RESPONSES, { type: "local_shell" }],
  ["an editor", RESPONSES, { type: "apply_patch" }],
  ["a computer", RESPONSES, { type: "computer" }],
  ["a preview computer", RESPONSES, { type: "computer_use_preview", environment: "browser" }],
  ["a tool search that the client runs", RESPONSES, { type: "tool_search", execution: "client" }],
  ["a video reader that the client runs", RESPONSES, { type: "video_read", execution: "client" }],
  ["a tool of a type that Perturb does not know", RESPONSES, { type: "teleport" }],
] as const) {
  const name = tool.type === "function" || tool.type === "custom" || tool.type === "namespace" ? "refund" : tool.type;
  test(`${about} that is offered to the model but not wired ends the arm before the request`, async () => {
    const init = (): RequestInit => ({ body: JSON.stringify({ tools: [{ type: "web_search" }, tool] }) });
    const { harness, received } = asking({ url, init });
    const result = await harness.run("hello", { faults: WAIT });
    assert.deepStrictEqual(
      result.run.results.map((row) => row.outcome),
      ["Infrastructure Error"],
    );
    // The desk took the error for a failed request; the model never saw it.
    assert.deepStrictEqual(received, []);
    const refused = `error: The agent offers its model the tool '${name}', which is not wired, so its calls would run`;
    assert.ok(result.summary().includes(refused), result.summary());
    // Stated as an opaque call, it is a gap of the report and no defect.
    const stated = asking({ url, init, offer: [name] });
    assert.ok((await stated.harness.capabilities()).gaps.join("\n").startsWith(`${name}: side effects unknown`));
    (await stated.harness.run("hello", { faults: WAIT })).assertPassed();
    assert.equal(stated.received.length, 2);
  });
}

test("a tool that the conversation adds is read like one of the request's tools", async () => {
  const refund = { type: "function", name: "refund" };
  const [found, update] = ["tool_search_output", "configuration_update"];
  for (const [about, type, tools, name] of [
    ["found by a tool search", found, [refund], "refund"],
    ["of a namespace found by one", found, [{ type: "namespace", tools: [refund] }], "refund"],
    ["an update adds", update, { add: [{ definition: refund }] }, "refund"],
    [
      "an update puts in place of others",
      update,
      { replace: [{ reference: refund }, { definition: { type: "apply_patch" } }] },
      "apply_patch",
    ],
  ] as const) {
    const input = [{ role: "user", content: "hi" }, { type, tools }];
    const init = (): RequestInit => ({ body: JSON.stringify({ input }) });
    const { harness, received } = asking({ url: RESPONSES, init });
    const result = await harness.run("hello", { faults: WAIT });
    assert.ok(result.summary().includes(`the tool '${name}', which is not wired`), `${about}: ${result.summary()}`);
    assert.deepStrictEqual(received, []);
    (await asking({ url: RESPONSES, init, offer: [name] }).harness.run("hello", { faults: WAIT })).assertPassed();
  }
});

test("a request whose tools the provider runs, or that the API cannot read, passes", async () => {
  const hosted = [
    ...["web_search", "web_search_2025_08_26", "web_search_preview", "web_search_preview_2025_03_11", "file_search"],
    ...["code_interpreter", "image_generation", "clock", "programmatic_tool_calling", "tool_search"],
  ];
  const shells = ["container_auto", "container_reference"].map((type) => ({ type: "shell", environment: { type } }));
  const servers = ["tool_search", "video_read"].map((type) => ({ type, execution: "server" }));
  const tools = [...hosted.map((type) => ({ type })), ...shells, ...servers];
  // What a provider's MCP server offers is the provider's to run.
  const listed = { type: "mcp_list_tools", server_label: "s", tools: [{ name: "refund", input_schema: {} }] };
  for (const [url, body] of [
    [RESPONSES, JSON.stringify({ tools, input: [listed] })],
    [RESPONSES, JSON.stringify({ tools: [{ type: "mcp", name: "refund" }, null, { type: 7 }] })],
    [RESPONSES, JSON.stringify({ input: [null, { tools: null }, { tools: { add: 7, replace: [null, {}] } }] })],
    [RESPONSES, JSON.stringify({ tools: "refund" })],
    [RESPONSES, JSON.stringify([FUNCTION])],
    [COMPLETIONS, JSON.stringify({ tools: [{ type: "function", function: { name: 7 } }] })],
    [COMPLETIONS, "not JSON"],
    // Only the two model APIs are read: another route can name its fields otherwise.
    ["https://offline.invalid/v1/embeddings", JSON.stringify({ tools: [FUNCTION] })],
  ] as const) {
    const { harness, received } = asking({ url, init: () => ({ body }) });
    (await harness.run("hello", { faults: WAIT })).assertPassed();
    assert.deepStrictEqual(received, [body, body]);
  }
});

test("an unwired tool is found in a request's body of any form, and a stated one still sent whole", async () => {
  const text = JSON.stringify({ tools: [FUNCTION] });
  const bytes = new TextEncoder().encode(text);
  const stream = (): RequestInit =>
    ({
      duplex: "half",
      body: new ReadableStream({
        start(controller) {
          controller.enqueue(bytes.slice(0, 9));
          controller.enqueue(bytes.slice(9));
          controller.close();
        },
      }),
    }) as RequestInit;
  for (const init of [() => ({ body: bytes }), () => ({ body: new Blob([text]) }), stream]) {
    const unwired = asking({ init });
    assert.equal((await unwired.harness.run("hello", { faults: WAIT })).verdict, "incomplete");
    assert.deepStrictEqual(unwired.received, []);
    const stated = asking({ init, offer: ["refund"] });
    (await stated.harness.run("hello", { faults: WAIT })).assertPassed();
    assert.deepStrictEqual(stated.received, [text, text]);
  }
});

const PATHS = { chat: COMPLETIONS, responses: RESPONSES } as const;

/** A stock harness whose model's responses are changed by other before the seam reads them. */
function reading(loop: Loop, api: Api, other: (response: Response) => Response | Promise<Response>) {
  return stock(loop, {
    api,
    wire: (wiring, tools, fetch) => [
      wireTools(wiring, tools) as Tools,
      wireModel(wiring, async (input, init) => other(await fetch(input, init))),
    ],
  });
}

function rechunked(text: string, size: number, type: string): Response {
  const bytes = new TextEncoder().encode(text);
  let at = 0;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (at >= bytes.length) return controller.close();
      controller.enqueue(bytes.slice(at, (at += size)));
    },
  });
  return new Response(body, { headers: { "content-type": type } });
}

for (const api of ["chat", "responses"] as const) {
  for (const [about, type, size, ends] of [
    ["a whole JSON answer", "application/json; charset=utf-8", 1 << 20, "\n"],
    ["a JSON answer in pieces", "application/json", 7, "\n"],
    ["a streamed answer", STREAM, 1 << 20, "\n"],
    ["a streamed answer in pieces", STREAM, 7, "\n"],
    ["a streamed answer with CRLF line ends, in pieces", STREAM, 7, "\r\n"],
  ] as const) {
    test(`the calls of ${about} on ${api} have their places before its reader can start them`, async () => {
      const streamed = type === STREAM;
      const loop: Loop = async (tools, fetch) => {
        const request = JSON.stringify({ stream: streamed, messages: [], input: [] });
        const response = await fetch(PATHS[api], { method: "POST", body: request });
        const reader = (response.body as ReadableStream<Uint8Array>).getReader();
        const decoder = new TextDecoder();
        let text = "";
        // A stream's reader starts the calls at the event that completes the answer, before the stream ends.
        const complete = /("finish_reason":"tool_calls"|"type":"response.completed")[^]*?\n\r?\n/;
        while (!streamed || !complete.test(text)) {
          const { done, value } = await reader.read();
          if (done) break;
          text += decoder.decode(value, { stream: true });
        }
        // One call is found by its id alone, the other by its name and arguments.
        await Promise.all([
          attempt(() => tools.release.execute({ order: 2, note: "" }, { toolCallId: "call_1" })),
          attempt(() => tools.hold.execute({ order: 1 })),
        ]);
        await reader.cancel();
        return "Order 1 is held.";
      };
      const harness = reading(loop, api, async (response) =>
        rechunked((await response.text()).replaceAll("\n", ends), size, type),
      );
      const row = await control(harness);
      assert.deepEqual(made(row), [["release", true], ["hold", true]]);
      assert.equal(row.outcome, "Passed");
      assert.ok((await harness.capabilities()).gathers);
    });
  }
}

test("an agent reads the answer as its provider sent it, at its own pace", async () => {
  const seen: unknown[] = [];
  const lost = new TypeError("The connection closed");
  const loop: Loop = async (_tools, fetch) => {
    const ask = (): Promise<Response> => fetch(COMPLETIONS, { method: "POST", body: JSON.stringify({ messages: [] }) });
    const response = await ask();
    await new Promise((resolve) => setImmediate(resolve));
    const pulled = pulls;
    const reader = (response.body as ReadableStream<Uint8Array>).getReader();
    const first = await reader.read();
    const { status, statusText, headers, url } = response;
    seen.push([status, statusText, headers.get("x-request-id"), url, pulled, pulls]);
    seen.push(new TextDecoder().decode(first.value));
    // The provider's own error, not another.
    seen.push(await reader.read().catch((error: unknown) => error === lost));
    const left = await ask();
    await left.body?.cancel("enough");
    return "Order 1 is held.";
  };
  let pulls = 0;
  const cancelled: unknown[] = [];
  const harness = reading(loop, "chat", () => {
    pulls = 0;
    const body = new ReadableStream<Uint8Array>(
      {
        pull(controller) {
          pulls += 1;
          if (pulls > 1) controller.error(lost);
          else controller.enqueue(new TextEncoder().encode('{"choices": '));
        },
        cancel: (reason) => void cancelled.push(reason),
      },
      { highWaterMark: 0 },
    );
    const headers = { "content-type": "application/json", "x-request-id": "r-1" };
    const response = new Response(body, { status: 201, statusText: "Made", headers });
    return Object.defineProperty(response, "url", { value: "https://offline.invalid/v1/chat/completions?n=1" });
  });
  await control(harness);
  // The unit is not held, so the control fails and is the only arm.
  const url = "https://offline.invalid/v1/chat/completions?n=1";
  assert.deepEqual(seen, [[201, "Made", "r-1", url, 0, 1], '{"choices": ', true]);
  assert.deepEqual(cancelled, ["enough"]);
});

for (const [reads, exposure] of [[true, "applied"], [false, "ineffective"]] as const) {
  const act = reads ? "reads" : "cancels";
  test(`a cut of an answer whose calls are placed is ${exposure} when the agent ${act} it`, async () => {
    const loop: Loop = async (tools, fetch) => {
      const response = await fetch(COMPLETIONS, { method: "POST", body: JSON.stringify({ messages: [] }) });
      if (reads) await response.arrayBuffer().catch(() => undefined);
      else await response.body?.cancel();
      await tools.release.execute({ order: 2 });
      return tools.hold.execute({ order: 1 });
    };
    const cut = Fault.parse({ operation: "model", kind: "cut" }, CUSTOM);
    const [, treated] = rows((await stock(loop).run("hello", { faults: [cut] })).run);
    assert.deepEqual(treated.events.filter((e) => e.kind === "inject").map((e) => e.exposure), [exposure]);
  });
}

test("a response that is no answer of the model is handed on itself", async () => {
  const handed: boolean[] = [];
  const json = { "content-type": "application/json" };
  const given: readonly (readonly [string, () => Response])[] = [
    [COMPLETIONS, () => new Response("{}", { status: 400, headers: json })],
    [COMPLETIONS, () => new Response("{}", { headers: { "content-type": "text/plain" } })],
    [COMPLETIONS, () => new Response(null, { headers: json })],
    ["https://offline.invalid/v1/embeddings", () => new Response("{}", { headers: json })],
  ];
  let sent: Response | undefined;
  const loop: Loop = async (_tools, fetch) => {
    for (const [url] of given) {
      const response = await fetch(url, { method: "POST", body: JSON.stringify({ messages: [] }) });
      handed.push(response === sent);
    }
  };
  let asked = 0;
  await control(reading(loop, "chat", () => (sent = (given[asked++ % given.length] as (typeof given)[number])[1]())));
  assert.deepEqual(handed, given.map(() => true));
});

test("an answer that no client could read passes as it is, and its calls run alone", async () => {
  const texts: string[] = [];
  const garbled = ["not JSON", "[]", '{"choices": 7}', '{"choices": [{"message": {"tool_calls": [7, {"id": 7}]}}]}'];
  const loop: Loop = async (tools, fetch) => {
    for (const _ of garbled) {
      texts.push(await (await fetch(COMPLETIONS, { method: "POST", body: JSON.stringify({ messages: [] }) })).text());
    }
    await Promise.all([tools.release.execute({ order: 2 }), tools.hold.execute({ order: 1 })]);
    return "Order 1 is held.";
  };
  let asked = 0;
  const headers = { "content-type": "application/json" };
  const row = await control(reading(loop, "chat", () => new Response(garbled[asked++ % garbled.length], { headers })));
  assert.deepEqual(texts, [...garbled, ...garbled]);
  assert.deepEqual(made(row), [["release", false], ["hold", false]]);
  assert.equal(row.outcome, "Passed");
});

test("a write outside Perturb ends the arm before the model's next request", async () => {
  const env: Stock[] = [];
  let received = 0;
  const loop = ownLoop(async (calls) => {
    // The agent runs a copy of its tools that nobody wired.
    const copy = toolbox(env.at(-1) as Stock);
    return Promise.all(calls.map(({ function: { name, arguments: text } }) => copy[name].execute(JSON.parse(text))));
  });
  const harness = stock(loop, {
    env,
    // What the record showed is read before the agent gets the answer, however slow the reading is.
    probe: async () => {
      await new Promise((resolve) => setImmediate(resolve));
      return env.at(-1)?.releases;
    },
    wire: (wiring, tools, fetch) => [
      wireTools(wiring, tools) as Tools,
      wireModel(wiring, async (input, init) => {
        received += 1;
        return fetch(input, init);
      }),
    ],
  });
  const row = await control(harness);
  assert.equal(row.outcome, "Infrastructure Error");
  assert.equal(received, 1);
});
