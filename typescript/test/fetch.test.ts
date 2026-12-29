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
  Fault,
  ValidationError,
  explore,
  phaseOf,
  run,
  type Run,
  type Scenario,
  type Session,
} from "../src/index.js";
import { INTERVENTIONS, faultFetch, type Fetch } from "../src/fetch.js";
import type { JsonObject } from "../src/model.js";
import { pythonJson } from "../src/report.js";
import { ROOT } from "./support.js";

const STREAM = "text/event-stream";
const CUSTOM = new Set(Object.keys(INTERVENTIONS));

// The SDK waits 0.5 s and more before it retries a timed-out request. The
// suite skips the wait, not the retry: the SDK still decides whether and how
// often to retry, and an injected status already says retry-after-ms: 0.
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
function decode(media: string, content: string): unknown {
  if (media === "application/json") return JSON.parse(content);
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
        event["data"] = JSON.parse(joined);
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

const REWRITES = ["truncate.json", "content-filter.json", "malformed-arguments.json"].map(conformance);

for (const file of REWRITES) {
  for (const item of file["cases"] as JsonObject[]) {
    test(`${file["kind"] as string} changes ${item["name"] as string} as the conformance file says`, async () => {
      const seen = new Map<string, [number, unknown]>();
      const scenario: Scenario = async (session) => {
        const send = faultFetch(session, served(item));
        let response: Response;
        try {
          response = await send(`https://offline.invalid${item["path"] as string}`, {
            method: "POST",
            body: "{}",
            headers: { "content-type": "application/json" },
          });
        } catch {
          // A framework may swallow the defect; the arm still ends as Infrastructure Error.
          return { done: 1 };
        }
        seen.set(arm(session), [response.status, decode(item["type"] as string, await response.text())]);
        return { done: 1 };
      };
      const faults = [{ operation: "model", kind: file["kind"] }];
      const status = (item["status"] as number | undefined) ?? 200;
      const [control, treated] = rows(await execute(plan(faults), scenario));
      assert.deepStrictEqual([control.outcome, seen.get("control")], ["Passed", [status, item["body"]]]);
      if (item["rewritten"] === null) {
        assert.equal(treated.outcome, "Infrastructure Error");
      } else {
        assert.deepStrictEqual([treated.outcome, seen.get("treatment")], ["Passed", [status, item["rewritten"]]]);
      }
      // v3alpha1 records whether the rewrite changed the response; one that
      // changed nothing cannot pass, though v1 above passes it.
      seen.clear();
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
      assert.deepStrictEqual(seen.get("treatment"), [status, item["rewritten"]]);
      assert.deepStrictEqual(
        [recorded.outcome, recorded.issues],
        item["exposure"] === "applied" ? ["Passed", []] : ["Not Exercised", ["unexposed-1"]],
      );
    });
  }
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
  assert.ok(seen[0] instanceof TypeError && /connection closed early/.test(seen[0].message), String(seen[0]));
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
  assert.deepStrictEqual(Object.fromEntries(Object.entries(INTERVENTIONS).map(([kind, h]) => [kind, phaseOf(h)])), {
    rate_limit: "admit",
    server_error: "admit",
    overloaded: "admit",
    prompt_filter: "admit",
    cut: "response",
    truncate: "response",
    content_filter: "response",
    malformed_arguments: "response",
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

for (const [kind, limit, error] of [
  ["rate_limit", 3, OpenAI.RateLimitError],
  ["overloaded", 3, OpenAI.InternalServerError],
  ["timeout", 3, OpenAI.APIConnectionTimeoutError],
  ["rate_limit", 1, null],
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
    assert.equal(treated.events.filter((e) => e.kind === "inject").length, limit);
    // The SDK makes three attempts by default; each attempt is one invocation.
    assert.equal(treated.events.filter((e) => e.kind === "call").length, error === null ? 2 : 3);
  });
}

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
  assert.ok(seen[0] instanceof TypeError && /connection closed early/.test(seen[0].message), String(seen[0]));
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
          choices: [{ index: 0, delta: { content: word }, finish_reason: null }],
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
 * the length limit or the content filter withheld text.
 */
function answering(fixed: boolean): Scenario {
  return async (session) => {
    const client = sdk(session, streamed);
    let words: string[] = [];
    for (let attempt = 0; attempt < (fixed ? 3 : 1); attempt += 1) {
      if (attempt > 0) session.mark("retry");
      words = [];
      let finish: string | null = null;
      try {
        const stream = await client.chat.completions.create({ ...ASK, stream: true });
        for await (const chunk of stream) {
          words.push(chunk.choices[0]?.delta.content ?? "");
          finish = chunk.choices[0]?.finish_reason ?? finish;
        }
      } catch (failure) {
        if (failure instanceof ExperimentStopped || session.signal.aborted) throw failure;
        continue;
      }
      if (finish !== "length" && finish !== "content_filter") break;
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
  // only the filters, the cut and the truncation, which the adapter offers,
  // reach the agent. The answer has no tool call, so malformed arguments change
  // nothing.
  assert.deepStrictEqual(
    broken.candidates.map((c) => [c.verdict, ...c.faults.map((f) => `${f.kind} ${f.invocation}`)]),
    [
      ["passed", "fail 1"],
      ["passed", "timeout 1"],
      ["violation", "content_filter 1"],
      ["violation", "cut 1"],
      ["passed", "malformed_arguments 1"],
      ["violation", "prompt_filter 1"],
      ["violation", "truncate 1"],
      ["passed", "fail 1", "fail 2"],
      ["passed", "fail 1", "timeout 2"],
      ["violation", "fail 1", "content_filter 2"],
      ["violation", "fail 1", "cut 2"],
      ["passed", "fail 1", "malformed_arguments 2"],
      ["violation", "fail 1", "prompt_filter 2"],
      ["violation", "fail 1", "truncate 2"],
      ["passed", "timeout 1", "fail 2"],
      ["passed", "timeout 1", "timeout 2"],
      ["violation", "timeout 1", "content_filter 2"],
      ["violation", "timeout 1", "cut 2"],
      ["passed", "timeout 1", "malformed_arguments 2"],
      ["violation", "timeout 1", "prompt_filter 2"],
      ["violation", "timeout 1", "truncate 2"],
    ],
  );
  // The filtered answer is empty, and the broken agent gives it as final.
  assert.deepStrictEqual(broken.findings[0]?.faults, [new Fault("model", "content_filter", "agent", null, 1)]);
  assert.deepStrictEqual(broken.candidates[2]?.evidence[1]?.metrics, new Map([["complete", 0]]));
  const fixed = await search(true);
  assert.deepStrictEqual([fixed.verdict, fixed.candidates.length], ["passed", 49]);
  // The Python and .NET adapter tests write the same document.
  const golden = readFileSync(join(ROOT, "conformance/explore-model.json"), "utf8").replace(/\r\n?/g, "\n");
  assert.equal(`${pythonJson(broken.document(), "indented")}\n`, golden);
});
