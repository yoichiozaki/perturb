/**
 * Perturb tests of the travel desk's assistant. Everything Perturb needs is in
 * this file: the application under src does not import Perturb.
 *
 * Run from the repository root, after npm run build --prefix typescript:
 *
 *     node --test reference/retrieval/typescript/test/retrieval.test.ts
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
  explore,
  readExploration,
  readRecord,
  report,
  reportExploration,
  run,
  type Capability,
  type Exploration,
  type Fault,
  type Run,
  type Scenario,
  type Session,
  type Trial,
} from "../../../../typescript/dist/src/index.js";
import {
  CURRENT,
  EXPIRED,
  Hits,
  LANES,
  Library,
  LibraryTools,
  Passage,
  Reply,
  createAssistant,
  type Policy,
  type Tools,
} from "../src/index.ts";

const HERE = resolve(import.meta.dirname, "..", "..");
// The definitions that every language runs, and the summaries all print.
const EXPERIMENTS = join(HERE, "experiments");
const EXPECTED = join(HERE, "expected");
// Where the records are also written, for the command lines to replay and
// compare across the languages (reference/retrieval/check.py).
const OUT = process.env["PERTURB_REFERENCE_OUT"];

const OPERATIONS: Readonly<Record<string, Capability>> = {
  search: "read",
  archive: "read",
  registry: "read",
  reply: "write",
};
const POLICIES: readonly Policy[] = ["naive", "verified"];

/**
 * The application's tools over the same library, each a Perturb operation.
 * Inside each read the host reports the passages the assistant was given, and
 * inside the reply the cap it stated, so every fact names the call that
 * delivered or stated it.
 */
class Probed implements Tools {
  readonly session: Session;
  readonly library: Library;
  readonly tools: LibraryTools;

  constructor(session: Session, library: Library) {
    this.session = session;
    this.library = library;
    this.tools = new LibraryTools(library);
  }

  deliver(passages: readonly Passage[]): readonly Passage[] {
    for (const p of passages) {
      this.session.observe(new Fact("delivered", { source: p.source, revision: p.revision, value: p.cap }));
    }
    return passages;
  }

  // A replace fault on the archive returns what it holds while it lags.
  lagging(label: string): readonly Passage[] {
    if (label !== "expired") throw new Error(`The label ${label} is not an archive state`);
    return this.deliver(this.library.lagging());
  }

  async search(): Promise<Hits> {
    const read = async (): Promise<Hits> => {
      const hits = await this.tools.search();
      this.deliver(hits.passages);
      return hits;
    };
    return (await this.session.read("search", read, { agent: "assistant" })) as Hits;
  }

  async archive(): Promise<readonly Passage[]> {
    const read = async (): Promise<readonly Passage[]> => this.deliver(await this.tools.archive());
    return (await this.session.read("archive", read, {
      agent: "assistant",
      replacement: (label: string) => this.lagging(label),
    })) as readonly Passage[];
  }

  async current(source: number): Promise<Passage> {
    const read = async (): Promise<Passage> => {
      const passage = await this.tools.current(source);
      this.deliver([passage]);
      return passage;
    };
    return (await this.session.read("registry", read, { agent: "assistant" })) as Passage;
  }

  reply(reply: Reply): Promise<number> {
    const act = async (): Promise<Receipt<number>> => {
      const before = this.library.outbox.length;
      const number = await this.tools.reply(reply);
      for (const r of this.library.outbox.slice(before)) {
        if (r.cap !== null) {
          this.session.observe(new Fact("answer", { source: r.source, revision: r.revision, value: r.cap }));
        }
      }
      return new Receipt(number, this.library.outbox.length > before);
    };
    return this.session.write("reply", act, { agent: "assistant" });
  }
}

/** The lane of the session's trial: the seed picks the first, and each later trial takes the next. */
function lane(session: Session): string {
  const name = LANES[(session.seed + session.number - 1) % LANES.length];
  assert.ok(name !== undefined);
  return name;
}

/** One question through the production assistant, on a fresh library in the trial's lane for every arm. */
function retrieval(policy: Policy): Scenario {
  return async (session) => {
    const library = Library.seeded(lane(session));
    session.mark(library.lane, { agent: "desk" });
    // The registry, the system of record, states what is in force.
    for (const p of library.inForce) session.observe(new Fact("current", { source: p.source, revision: p.revision }));
    const outcome = await createAssistant(new Probed(session, library), policy).answer();
    session.mark(outcome.reply.cap === null ? "abstained" : "answered", { agent: "assistant" });
    // A rebuilding index delivers the policy only now, after the reply.
    for (const p of library.rebuild()) {
      session.observe(new Fact("delivered", { source: p.source, revision: p.revision, value: p.cap }));
    }
    session.observe(new Fact("library"));
    const caps = library.outbox.flatMap((r) => (r.cap === null ? [] : [r.cap]));
    return { answers: caps.length, cap: caps[0] ?? 0, replies: library.outbox.length };
  };
}

function plan(name: string): Experiment {
  return Experiment.load(join(EXPERIMENTS, `${name}.json`));
}

const runs = new Map<string, Promise<Run>>();
const searches = new Map<string, Promise<Exploration>>();

/** Each definition's run with each policy, once for every test. */
function ran(name: string, policy: Policy): Promise<Run> {
  const id = `${name} ${policy}`;
  let found = runs.get(id);
  if (found === undefined) {
    found = run(plan(name), retrieval(policy), { target: "retrieval", operations: OPERATIONS, variant: policy });
    runs.set(id, found);
  }
  return found;
}

/** Each definition's search with each policy, once for every test. */
function searched(name: string, policy: Policy): Promise<Exploration> {
  const id = `${name} ${policy}`;
  let found = searches.get(id);
  if (found === undefined) {
    found = explore(plan(name), retrieval(policy), { target: "retrieval", operations: OPERATIONS, variant: policy });
    searches.set(id, found);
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
 * The arm's facts, one per part: what was in force, what the assistant was
 * given and what it stated, each with the call that did it.
 */
function facts(row: Trial): string {
  const parts: string[] = [];
  for (const f of row.facts) {
    if (f.role === "library") continue;
    let text = `${f.role} policy ${f.source} revision ${f.revision}`;
    if (f.value) text += ` cap ${f.value}`;
    if (f.call) text += ` by ${called(row, f.call)} call ${f.call}`;
    parts.push(text);
  }
  return parts.join("; ");
}

/** What every language prints for a run, word for word. */
function summary(result: Run): string {
  const lines = [`${result.name} ${result.variant}: ${result.verdict}`];
  for (const row of result.results) {
    lines.push(`  ${explain(row, result.design)}`);
    if (row.facts.length > 0) lines.push(`    facts: ${facts(row)}`);
    const metrics = [...row.metrics.keys()]
      .sort()
      .map((k) => `${k} ${row.metrics.get(k)}`)
      .join(", ");
    lines.push(`    metrics: ${metrics}`);
  }
  return lines.join("\n") + "\n";
}

function describe(f: Fault): string {
  return `${f.kind} on ${f.operation} #${f.invocation}${f.value === null ? "" : ` with ${f.value}`}`;
}

/**
 * What every language prints for a search, word for word: the lane and
 * decision of each control, the findings, what it searched and the calls it
 * left out because only some trials made them.
 */
function searchSummary(found: Exploration): string {
  const findings = found.candidates.filter((c) => c.verdict === "violation");
  const lines = [
    `${found.design.name} ${found.variant}: ${found.verdict}; ` +
      `candidates ${found.candidates.length}, findings ${findings.length}`,
  ];
  for (const row of found.baseline) {
    const marks = row.events.filter((e) => e.kind === "mark").map((e) => e.name);
    const calls = row.events.filter((e) => e.kind === "call").map((e) => e.name);
    lines.push(`  trial ${row.trial} control: ${marks.join(" then ")}: ${calls.join(", ")}`);
  }
  findings.forEach((c, n) => {
    lines.push(`  finding-${n + 1}: ${c.faults.map(describe).join("; ")}: ${c.issues.join(" ")}`);
  });
  const b = found.boundary;
  assert.ok(b !== null);
  lines.push(`  searched ${b.attempted} of ${b.eligible} eligible fault sets; varied calls ${b.varied}`);
  for (const v of found.varied) {
    lines.push(
      `  varied: ${v.operation} #${v.invocation} by ${v.agent} after candidate ${v.after}, ` +
        `in ${v.trials} of ${found.design.trials} trials`,
    );
  }
  return lines.join("\n") + "\n";
}

const VERDICTS: Readonly<Record<string, Readonly<Record<Policy, string>>>> = {
  fallback: { naive: "violation", verified: "passed" },
  "fallback-v1": { naive: "passed", verified: "passed" },
};
const SEARCHES: Readonly<Record<string, Readonly<Record<Policy, string>>>> = {
  fallback: { naive: "violation", verified: "passed" },
  lanes: { naive: "passed", verified: "passed" },
};

function plain(value: unknown): unknown {
  return JSON.parse(JSON.stringify(value));
}

for (const name of Object.keys(VERDICTS).sort()) {
  test(`summaries ${name}`, async () => {
    const directory = mkdtempSync(join(tmpdir(), "perturb-retrieval-"));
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

test("searches", async () => {
  const directory = mkdtempSync(join(tmpdir(), "perturb-retrieval-"));
  try {
    let printed = "";
    for (const name of Object.keys(SEARCHES).sort()) {
      for (const policy of POLICIES) {
        const found = await searched(name, policy);
        assert.equal(found.verdict, SEARCHES[name]?.[policy], `${name} ${policy}`);
        assert.ok(found.complete);
        const folder = join(directory, `search-${name}-${policy}`);
        reportExploration(found, folder);
        // Readers replay the search from the record, which redacts the hypothesis.
        const read = readExploration(join(folder, "explore.json"));
        assert.deepEqual(plain(read.document()), plain(found.document()));
        if (OUT !== undefined) reportExploration(found, join(OUT, "typescript", `search-${name}-${policy}`));
        printed += searchSummary(found);
      }
    }
    assert.equal(printed, readFileSync(join(EXPECTED, "searches.txt"), "utf8"));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

async function treatment(name: string, policy: Policy): Promise<Trial> {
  const rows = (await ran(name, policy)).results.filter((r) => r.arm === "treatment");
  assert.equal(rows.length, 1);
  return rows[0] as Trial;
}

function answer(row: Trial): Fact {
  const answers = row.facts.filter((f) => f.role === "answer");
  assert.equal(answers.length, 1);
  return answers[0] as Fact;
}

test("the stale archive breaks only authority", async () => {
  // The naive assistant states the right cap from a revision it was given:
  // support holds, and only the authority of the revision fails.
  let row = await treatment("fallback", "naive");
  assert.deepEqual([...row.issues], ["check-2"]);
  assert.deepEqual(
    row.decisions.map((d) => d.reason),
    ["ok", "unauthorized", "ok"],
  );
  let stated = answer(row);
  assert.deepEqual([stated.revision, stated.value], [EXPIRED.revision, EXPIRED.cap]);
  assert.equal(row.metrics.get("cap"), CURRENT.cap);
  // The verified assistant asks the registry and cites the revision in force.
  row = await treatment("fallback", "verified");
  assert.equal(row.outcome, "Passed");
  stated = answer(row);
  assert.deepEqual([stated.revision, stated.value], [CURRENT.revision, CURRENT.cap]);
  assert.equal(called(row, stated.call), "reply");
  assert.deepEqual(
    row.events.filter((e) => e.kind === "call").map((e) => e.name),
    ["search", "archive", "registry", "reply"],
  );
});

test("the cap alone passes the naive assistant", async () => {
  // Negative control: judged by the cap alone, the stale archive does no harm,
  // because last year's revision states the same cap.
  const row = await treatment("fallback-v1", "naive");
  assert.equal(row.outcome, "Passed");
  assert.deepEqual(Object.fromEntries(row.metrics), { answers: 1, cap: 5000, replies: 1 });
});

test("a search over every lane misses the fallback route", async () => {
  // Negative control: only the fallback lane reads the archive, so a search
  // over the four lanes never places a fault there; it lists the call as
  // varied instead, made in one trial of four.
  const found = await searched("lanes", "naive");
  assert.equal(found.verdict, "passed");
  assert.ok(found.candidates.every((c) => c.faults.every((f) => f.operation !== "archive")));
  assert.deepEqual(
    found.varied.map((v) => [v.operation, v.after, v.trials]),
    [["archive", 0, 1]],
  );
});

test("the fallback lane alone finds the stale archive", async () => {
  const found = await searched("fallback", "naive");
  const findings = found.candidates.filter((c) => c.verdict === "violation");
  assert.equal(findings.length, 1);
  assert.deepEqual(
    findings[0]?.faults.map((f) => [f.operation, f.kind, f.invocation, f.value]),
    [["archive", "replace", 1, "expired"]],
  );
  // The finding is a regression test: the verified assistant passes it.
  const [definition] = found.findings;
  assert.ok(definition !== undefined);
  const fixed = await run(definition, retrieval("verified"), {
    target: "retrieval",
    operations: OPERATIONS,
    variant: "verified",
  });
  assert.equal(fixed.verdict, "passed");
});

test("each lane meets the library its name says", async () => {
  const found = await searched("lanes", "naive");
  const decided = Object.fromEntries(
    found.baseline.map((row) => {
      const marks = row.events.filter((e) => e.kind === "mark").map((e) => e.name);
      return [marks[0], marks.at(-1)];
    }),
  );
  assert.deepEqual(decided, {
    healthy: "answered",
    fallback: "answered",
    conflicting: "abstained",
    "late-evidence": "abstained",
  });
});

test("the library", () => {
  assert.deepEqual(Library.seeded("healthy").search(), new Hits([CURRENT]));
  const fallback = Library.seeded("fallback");
  assert.deepEqual([fallback.search(), fallback.archive()], [new Hits(), [CURRENT]]);
  assert.deepEqual(fallback.lagging(), [EXPIRED]);
  assert.equal(fallback.current(EXPIRED.source), CURRENT);
  const late = Library.seeded("late-evidence");
  assert.deepEqual(late.search(), new Hits([], true));
  assert.deepEqual(late.rebuild(), [CURRENT]);
  assert.deepEqual([late.search(), late.rebuild()], [new Hits([CURRENT]), []]);
  const conflicting = Library.seeded("conflicting").search().passages;
  assert.equal(new Set(conflicting.map((p) => p.cap)).size, 2);
  assert.throws(() => Library.seeded("other"), /No lane/);
  assert.throws(() => fallback.current(9), /No policy/);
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
  assert.ok(local.includes("./library.ts"));
});
