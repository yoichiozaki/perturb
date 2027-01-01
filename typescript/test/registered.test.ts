/** What a perturb.dev/v3 record registered (ADR 0052, #71). */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import {
  Experiment,
  Exploration,
  Registered,
  Run,
  ValidationError,
  builtin,
  compareSearches,
  comparison,
  decode,
  explore,
  readDocument,
  run,
  searchLines,
  type Capability,
  type CustomPhase,
} from "../src/index.js";
import { readExplorationDocument, type JsonObject } from "../src/reader.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

const VECTORS = decode(readFileSync(join(ROOT, "conformance/registered.json"), "utf8")) as unknown as {
  readonly rename: string;
  readonly runs: { readonly [name: string]: Json };
  readonly searches: { readonly [name: string]: Json };
  readonly cases: readonly Json[];
  readonly comparisons: readonly Json[];
};

const RECORDS = new Map<string, Promise<string>>();

function record(name: string): Promise<string> {
  let found = RECORDS.get(name);
  if (found === undefined) {
    const settings = VECTORS.runs[name] as Json;
    const plan = Experiment.load(join(ROOT, settings["definition"] as string));
    const variant = settings["variant"] as string;
    const [scenario, operations] = builtin(plan.target, variant);
    found = run(plan, scenario, { target: plan.target, operations, variant }).then((r) => JSON.stringify(r.document()));
    RECORDS.set(name, found);
  }
  return found;
}

function searched(name: string, manifest: Readonly<Record<string, string>> = {}): Promise<string> {
  const key = `${name}\u0000${JSON.stringify(manifest)}`;
  let found = RECORDS.get(key);
  if (found === undefined) {
    const settings = VECTORS.searches[name] as Json;
    const plan = Experiment.load(join(ROOT, settings["definition"] as string));
    const variant = settings["variant"] as string;
    const [scenario, operations] = builtin(plan.target, variant);
    found = explore(plan, scenario, {
      target: plan.target,
      operations,
      variant,
      depth: settings["depth"] as number,
      budget: settings["budget"] as number,
      manifest,
    }).then((e) => JSON.stringify(e.document()));
    RECORDS.set(key, found);
  }
  return found;
}

function accepted(document: Json, search: boolean): boolean {
  try {
    if (search) readExplorationDocument(document as JsonObject);
    else readDocument(document);
  } catch (error) {
    if (error instanceof ValidationError) return false;
    throw error;
  }
  return true;
}

function rows(document: Json, search: boolean): Json[] {
  if (!search) return document["results"] as Json[];
  const boundary = document["boundary"] as Json;
  return [
    ...(boundary["baseline"] as Json[]),
    ...(boundary["extended"] as Json[]).flatMap((x) => x["rows"] as Json[]),
    ...(document["candidates"] as Json[]).flatMap((c) => c["evidence"] as Json[]),
  ];
}

/** Each document with one call, commit or unknown effect, or one listed call, renamed to an operation that was not registered. */
function renamed(text: string, search: boolean): Json[] {
  const documents: Json[] = [];
  const document = JSON.parse(text) as Json;
  rows(document, search).forEach((row, r) => {
    (row["events"] as Json[]).forEach((event, n) => {
      if (["call", "commit", "unknown"].includes(event["kind"] as string)) {
        const copied = JSON.parse(text) as Json;
        ((rows(copied, search)[r] as Json)["events"] as Json[])[n]!["name"] = VECTORS.rename;
        documents.push(copied);
      }
    });
  });
  if (search) {
    const calls = (document["boundary"] as Json)["calls"] as Json[];
    calls.forEach((_, n) => {
      const copied = JSON.parse(text) as Json;
      ((copied["boundary"] as Json)["calls"] as Json[])[n]!["operation"] = VECTORS.rename;
      documents.push(copied);
    });
  }
  return documents;
}

const SOURCES: [string, boolean][] = [
  ...Object.keys(VECTORS.runs).map((name): [string, boolean] => [name, false]),
  ...Object.keys(VECTORS.searches).map((name): [string, boolean] => [name, true]),
];

for (const [name, search] of SOURCES) {
  test(`${search ? "a search" : "a run"} of ${name} states what was registered and refuses a renamed operation`, async () => {
    const settings = (search ? VECTORS.searches : VECTORS.runs)[name] as Json;
    const text = await (search ? searched(name) : record(name));
    const document = JSON.parse(text) as Json;
    assert.deepStrictEqual(document["registered"], JSON.parse(JSON.stringify(settings["registered"])));
    assert.deepStrictEqual(Object.keys(document), settings["keys"]);
    assert.ok(accepted(document, search));
    const forged = renamed(text, search);
    assert.equal(forged.length, settings["renamed"]);
    assert.deepStrictEqual(forged.filter((d) => accepted(d, search)), []);
  });
}

for (const name of Object.keys(VECTORS.runs)) {
  test(`an agent renamed in every event of ${name} stays undetectable`, async () => {
    const document = JSON.parse(await record(name)) as Json;
    for (const row of document["results"] as Json[]) {
      for (const event of row["events"] as Json[]) event["agent"] = `${event["agent"] as string}x`;
    }
    assert.ok(accepted(document, false));
  });
}

function edit(document: Json, edits: readonly Json[]): Json {
  for (const change of edits) {
    const path = change["path"] as string[];
    let node = document;
    for (const key of path.slice(0, -1)) node = node[key] as Json;
    const last = path[path.length - 1] as string;
    if (change["remove"] === true) delete node[last];
    else node[last] = JSON.parse(JSON.stringify(change["value"]));
  }
  return document;
}

for (const c of VECTORS.cases) {
  test(`registered vector ${c["name"] as string}`, async () => {
    const search = "search" in c;
    const text = await (search ? searched(c["search"] as string) : record(c["run"] as string));
    const document = edit(JSON.parse(text) as Json, (c["edits"] as Json[] | undefined) ?? []);
    if ("operations" in c) {
      const registered = document["registered"] as Json;
      const operations = new Map(Object.entries(registered["operations"] as Json));
      for (let n = 0; operations.size < (c["operations"] as number); n += 1) {
        operations.set(`o${String(n).padStart(3, "0")}`, "call");
      }
      registered["operations"] = Object.fromEntries([...operations].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
    }
    assert.equal(accepted(document, search), c["accepted"] === true);
  });
}

function stated(value: Json): Registered {
  return new Registered(
    new Map(Object.entries(value["operations"] as Json) as [string, Capability][]),
    new Map(Object.entries(value["kinds"] as Json) as [string, CustomPhase][]),
  );
}

for (const c of VECTORS.comparisons) {
  test(`two searches compare by their findings and name what differs: ${c["name"] as string}`, async () => {
    const side = async (given: Json): Promise<Exploration> => {
      const found = readExplorationDocument(
        JSON.parse(await searched(c["search"] as string, given["manifest"] as Record<string, string>)) as JsonObject,
      );
      if (!("registered" in given) && !("environment" in given)) return found;
      return new Exploration(
        found.design,
        found.variant,
        found.depth,
        found.budget,
        found.control,
        found.candidates,
        found.complete,
        found.varied,
        found.boundary,
        found.baseline,
        "registered" in given ? stated(given["registered"] as Json) : found.registered,
        { ...found.manifest, ...((given["environment"] ?? {}) as Record<string, string>) },
      );
    };
    const change = compareSearches(await side(c["before"] as Json), await side(c["after"] as Json));
    assert.equal(change.verdict, c["verdict"]);
    assert.deepStrictEqual(JSON.parse(JSON.stringify(change.registered)), JSON.parse(JSON.stringify(c["registered"])));
    assert.deepStrictEqual(JSON.parse(JSON.stringify(change.manifest)), JSON.parse(JSON.stringify(c["manifest"])));
    const lines = searchLines(change);
    const expected = c["lines"] as string[];
    assert.deepStrictEqual(lines.slice(lines.length - expected.length), expected);
  });
}

test("a comparison of two runs names what their hosts registered", async () => {
  const before = readDocument(JSON.parse(await record("hold")));
  const registered = before.registered as Registered;
  const after = new Run(
    before.name,
    before.target,
    before.variant,
    before.results,
    before.design,
    before.manifest,
    before.apiVersion,
    new Registered(new Map([...registered.operations, ["audit", "call"]]), new Map()),
  );
  assert.deepStrictEqual(JSON.parse(JSON.stringify(comparison(before, after).registered)), {
    added: { operations: { audit: "call" }, kinds: {} },
    removed: { operations: {}, kinds: {} },
  });
  assert.throws(() => comparison([before, after], [before]), /registrations differ/);
});

function definition(name: string, change: (raw: Json) => void): Experiment {
  const raw = JSON.parse(readFileSync(join(ROOT, (VECTORS.runs[name] as Json)["definition"] as string), "utf8")) as Json;
  change(raw);
  return Experiment.parse(raw);
}

test("a v3 run registers at most 256 operations", async () => {
  const plan = definition("inflight", () => undefined);
  const [scenario, operations] = builtin(plan.target, "fixed");
  const many = new Map(operations);
  for (let n = 0; many.size < 257; n += 1) many.set(`o${String(n).padStart(3, "0")}`, "call");
  await assert.rejects(run(plan, scenario, { target: plan.target, operations: many }), /at most 256 operations/);
  // v1 records list no registrations, so the bound does not apply there.
  const v1 = definition("inflight", (raw) => {
    raw["apiVersion"] = "perturb.dev/v1";
    delete raw["sampling"];
    raw["checks"] = (raw["checks"] as Json[]).filter((check) => check["kind"] !== "committed");
  });
  assert.ok(await run(v1, scenario, { target: plan.target, operations: many }));
});

test("only a v3 search records a manifest", async () => {
  const plan = definition("inflight", () => undefined);
  const [scenario, operations] = builtin(plan.target, "fixed");
  const v1 = definition("inflight", (raw) => {
    raw["apiVersion"] = "perturb.dev/v1";
    delete raw["sampling"];
    raw["checks"] = (raw["checks"] as Json[]).filter((check) => check["kind"] !== "committed");
  });
  await assert.rejects(
    explore(v1, scenario, { target: plan.target, operations, manifest: { model: "m" } }),
    /records a manifest/,
  );
  await assert.rejects(
    explore(plan, scenario, { target: plan.target, operations, manifest: { token: "x" } }),
    /credential/,
  );
});
