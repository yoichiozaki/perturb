/**
 * The TypeScript counterpart of benchmarks/large.py: writes or reads the
 * largest record a run can produce and prints what it cost as JSON.
 *
 *   node dist/bench/large.js write DIR     run, then write the record and its report
 *   node dist/bench/large.js write-v3 DIR  the same for the densest v3 record
 *   node dist/bench/large.js read RECORD   read a record back
 *
 * conformance/limits.py runs it with the other SDKs' benchmarks.
 */
import { AsyncLocalStorage } from "node:async_hooks";
import { statSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import {
  Experiment,
  Fact,
  Injected,
  RECORD_LIMIT,
  Receipt,
  V1_RECORD_LIMIT,
  V3,
  readRecord,
  report,
  run,
  type FaultContext,
  type Session,
} from "../src/index.js";

const LONG = 64;
const AGENT = "a".repeat(LONG);
const METRICS: Record<string, number> = Object.fromEntries(
  Array.from({ length: 255 }, (_, i) => [`metric${String(i).padStart(3, "0")}`.padEnd(LONG, "x"), 1_000_000]),
);
// The most host provenance a record can hold, made of the characters the
// readers' structure check counts.
const MANIFEST: Record<string, string> = Object.fromEntries(
  Array.from({ length: 32 }, (_, i) => [`host${String(i).padStart(2, "0")}`, "{[,"[i % 3]!.repeat(128)]),
);

// Mirrors PLAN in benchmarks/large.py: every label at its 64-character limit,
// 100 trials, 256 metrics per arm, and each trace within one event of the
// 2,048-event cap. A call needs room for its own events, so the arm reads
// first and marks afterwards.
function plan(trials: number): Experiment {
  return Experiment.parse({
    apiVersion: "perturb.dev/v1",
    name: "l".repeat(LONG),
    target: "t".repeat(LONG),
    hypothesis: "The largest record stays readable.",
    seed: 0,
    trials,
    faults: [{ operation: "lookup", kind: "replace", value: "v".repeat(LONG) }],
    checks: [{ kind: "min", metric: "reads", limit: 1 }],
  });
}

async function scenario(session: Session): Promise<Record<string, number>> {
  const value = await session.read("lookup", async () => "primary", { agent: AGENT });
  for (let i = 0; i < 2046; i += 1) session.mark("m".repeat(LONG), { agent: AGENT });
  return { ...METRICS, reads: value === "primary" || value === "v".repeat(LONG) ? 1 : 0 };
}

// Mirrors PLAN_V3 in benchmarks/large.py: v3 adds call, stop and
// exposure to injections, so its densest record injects on almost every event,
// and the workload reports every custom effect as ineffective, the longest
// exposure. Each arm also reports the most facts an arm can hold, every slot at
// its maximum, and 31 fact checks decide over them. It declares a domain, so
// every event records the arm's virtual time, and the arm first waits until
// the clock has eight digits.
const KINDS = Array.from({ length: 15 }, (_, i) => `kind${String(i).padStart(2, "0")}`.padEnd(LONG, "k"));
const POST = "p".repeat(LONG);
const ROLE = "f".repeat(LONG);
const LATE = 86_399_999;
const FACT = new Fact(ROLE, { subject: 255, value: 1_000_000, revision: 255, actor: 255, unit: 255, source: 255 });

function densest(trials: number): Experiment {
  return Experiment.parse(
    {
      apiVersion: V3,
      sampling: "scripted",
      name: "l".repeat(LONG),
      target: "t".repeat(LONG),
      hypothesis: "The largest record stays readable.",
      trials,
      seed: 0,
      max_calls: 256,
      faults: [...KINDS, "response_loss"].map((kind) => ({ operation: POST, kind, limit: 256 })),
      checks: [
        { kind: "min", metric: "reads", limit: 1 },
        ...Array.from({ length: 31 }, () => ({ kind: "count", role: ROLE, max: 64 })),
      ],
      facts: [
        {
          role: ROLE,
          subject: [255, 255],
          revision: [255, 255],
          actor: [255, 255],
          unit: [255, 255],
          source: [255, 255],
          value: [1_000_000, 1_000_000],
        },
      ],
      domains: { ["d".repeat(LONG)]: [POST] },
    },
    { custom: new Set(KINDS) },
  );
}

const PENDING = new AsyncLocalStorage<[number, number][]>();

async function proceed(context: FaultContext): Promise<"continue"> {
  PENDING.getStore()!.push([context.attempt, context.rule]);
  return "continue";
}

async function dense(session: Session): Promise<Record<string, number>> {
  // A treatment write records 18 events, a control write 2: 113 writes stay
  // under the 2,028-event threshold at which the engine stops admitting calls.
  const pending: [number, number][] = [];
  return PENDING.run(pending, async () => {
    await session.clock.sleep(LATE);
    for (let i = 0; i < 113; i += 1) {
      try {
        await session.write(POST, async () => new Receipt(1, true), { agent: AGENT });
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
      }
      for (const [attempt, rule] of pending) session.expose(attempt, rule, false);
      pending.length = 0;
    }
    for (let i = 0; i < 2048 - 113 * (session.treatment ? 18 : 2); i += 1) {
      session.mark("m".repeat(LONG), { agent: AGENT });
    }
    for (let i = 0; i < 64; i += 1) session.observe(FACT);
    return { ...METRICS, reads: 1 };
  });
}

/** Run the largest (v1) or densest (v3) definition and write its record and report to directory. */
export async function write(directory: string, isDense: boolean, trials = 100): Promise<Record<string, number>> {
  let start = performance.now();
  const definition = isDense ? densest(trials) : plan(trials);
  const result = await run(definition, isDense ? dense : scenario, {
    target: definition.target,
    operations: isDense ? { [POST]: "write" } : { lookup: "read" },
    ...(isDense ? { interventions: Object.fromEntries(KINDS.map((kind) => [kind, proceed])) } : {}),
    variant: "w".repeat(LONG),
    manifest: MANIFEST,
  });
  const ran = (performance.now() - start) / 1000;
  if (isDense) {
    const unexposed = KINDS.map((_, n) => `unexposed-${n + 1}`).join(",");
    const designed = result.results.every((row) =>
      row.arm === "control"
        ? row.outcome === "Passed" && row.issues.length === 0
        : row.outcome === "Not Exercised" && row.issues.join(",") === unexposed,
    );
    if (!designed) throw new Error("The densest record's arms did not end as designed");
  } else if (result.verdict !== "passed") {
    throw new Error(`The largest record's run did not pass: ${result.verdict}`);
  }
  start = performance.now();
  report(result, directory);
  return {
    run_s: ran,
    report_s: (performance.now() - start) / 1000,
    events: result.results.reduce((sum, row) => sum + row.events.length, 0),
    record_bytes: statSync(join(directory, "run.json")).size,
    report_bytes: statSync(join(directory, "report.html")).size,
  };
}

function read(record: string): Record<string, number> {
  const start = performance.now();
  const result = readRecord(record);
  return {
    read_s: (performance.now() - start) / 1000,
    events: result.results.reduce((sum, row) => sum + row.events.length, 0),
  };
}

if (process.argv[1] !== undefined && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [mode, path] = process.argv.slice(2);
  if (path === undefined || !["write", "write-v3", "read"].includes(mode ?? "")) {
    throw new Error("Use large write DIR, large write-v3 DIR or large read RECORD.");
  }
  const cost = mode === "read" ? read(path) : await write(path, mode === "write-v3");
  console.log(
    JSON.stringify({
      sdk: "typescript",
      ...cost,
      limit_bytes: mode === "write" ? V1_RECORD_LIMIT : RECORD_LIMIT,
      // maxRSS is in kilobytes.
      peak_resident_bytes: process.resourceUsage().maxRSS * 1024,
    }),
  );
}
