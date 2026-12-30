/**
 * Comparing the findings of two explorations of one definition
 * (python/tests/test_compare_search.py, ADR 0039).
 */

import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
  Boundary,
  Candidate,
  Experiment,
  Exploration,
  Fault,
  Injected,
  Registered,
  Treatments,
  VariedCall,
  builtin,
  compareSearches,
  explore,
  readExploration,
  reportExploration,
  reportSearchComparison,
  searchLines,
  type SearchChange,
} from "../src/index.js";
import { exact } from "../src/exploration.js";
import { ROOT } from "./support.js";

const GATE = join(ROOT, "experiments/explore/refund-gate.json");
const INFLIGHT = join(ROOT, "experiments/attempts/inflight.json");
const CANARY = join(ROOT, "experiments/compare/canary.json");
const ROLLOUT = join(ROOT, "experiments/compare/canary-rollout.json");
const LOST = { operation: "issue_refund", kind: "response_loss", agent: "agent", invocation: 1 };

function plan(edit: (definition: Record<string, unknown>) => void = () => {}): Experiment {
  const definition = JSON.parse(readFileSync(GATE, "utf8")) as Record<string, unknown>;
  edit(definition);
  return Experiment.parse(definition);
}

function search(variant: string, budget = 256, design: Experiment = plan(), depth = 2): Promise<Exploration> {
  const [scenario, operations] = builtin(design.target, variant);
  return explore(design, scenario, { target: design.target, operations, variant, budget, depth });
}

function load(path: string, edit: (definition: Record<string, unknown>) => void = () => {}): Experiment {
  const definition = JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>;
  edit(definition);
  return Experiment.parse(definition);
}

function named(faults: readonly { kind: unknown; operation: unknown; invocation: unknown }[]): string {
  return faults.map((f) => `${String(f.kind)} ${String(f.operation)} ${String(f.invocation)}`).join(" + ");
}

function sets(changes: readonly SearchChange[]): string[] {
  return changes.map((c) => named(c.faults as never));
}

/** The search with some of its parts replaced, in memory. */
function rebuilt(
  e: Exploration,
  parts: {
    candidates?: readonly Candidate[];
    depth?: number;
    varied?: readonly VariedCall[];
    kinds?: readonly string[];
  },
): Exploration {
  const stated = e.registered as Registered;
  const registered =
    parts.kinds === undefined
      ? stated
      : new Registered(stated.operations, new Map(parts.kinds.map((k) => [k, "response"] as const)));
  return new Exploration(
    e.design,
    e.variant,
    parts.depth ?? e.depth,
    e.budget,
    e.control,
    parts.candidates ?? e.candidates,
    e.complete,
    parts.varied ?? e.varied,
    e.boundary,
    e.baseline,
    registered,
    e.manifest,
  );
}

function edited(
  c: Candidate,
  parts: { verdict?: "incomplete" | "ineffective"; issues?: string[]; faults?: Fault[] },
): Candidate {
  return new Candidate(
    parts.faults ?? c.faults,
    parts.verdict ?? c.verdict,
    parts.issues ?? c.issues,
    c.evidence,
    c.treatments,
    c.exposures,
    c.exposed,
  );
}

function verified(exploration: Exploration, directory: string): Exploration {
  reportExploration(exploration, directory);
  return readExploration(join(directory, "explore.json"));
}

function scratch(): string {
  return mkdtempSync(join(tmpdir(), "perturb-changes-"));
}

test("a new finding fails and a fixed one passes", async () => {
  const fixed = await search("fixed");
  const broken = await search("broken");
  assert.deepEqual([fixed.verdict, broken.verdict], ["passed", "violation"]);
  const directory = scratch();
  try {
    // One side as written and verified, the other in memory: the redacted hypothesis still matches.
    const regressed = compareSearches(fixed, verified(broken, join(directory, "broken")));
    assert.equal(regressed.verdict, "violation");
    assert.deepEqual(regressed.new, [
      { finding: 1, faults: [LOST], issues: ["check-1"], before: "passed", after: "violation" },
    ]);
    assert.deepEqual([regressed.persisting, regressed.fixed], [[], []]);
    const improved = compareSearches(broken, verified(fixed, join(directory, "fixed")));
    assert.equal(improved.verdict, "passed");
    assert.deepEqual(improved.new, []);
    assert.deepEqual(
      improved.fixed.map((c) => [c.faults, c.before, c.after]),
      [[[LOST], "violation", "passed"]],
    );
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test("a known finding does not fail the comparison", async () => {
  const broken = await search("broken");
  const known = compareSearches(broken, broken);
  assert.deepEqual([known.verdict, known.new, known.fixed], ["passed", [], []]);
  assert.deepEqual(
    known.persisting.map((c) => c.faults),
    [[LOST]],
  );
  // The later search still fails on its own.
  assert.equal(known.after.verdict, "violation");
});

test("a finding a cut earlier search never ran is unsearched", async () => {
  // A budget of 2 stops the earlier search before the lost reply, so it
  // cannot say whether the later finding is new.
  const early = await search("fixed", 2);
  assert.equal(early.complete, false);
  const change = compareSearches(early, await search("broken"));
  assert.equal(change.verdict, "incomplete");
  assert.deepEqual(change.new, []);
  assert.deepEqual(
    change.unsearched.map((c) => c.before),
    ["not run"],
  );
  assert.deepEqual(change.reasons, [
    "the earlier search could not cover 1 later finding: explore the baseline again with the same depth, budget and kinds",
  ]);
  // Negative control: the complete earlier search calls it new.
  assert.equal(compareSearches(await search("fixed"), await search("broken")).verdict, "violation");
});

test("a superset of an earlier finding is masked, not new", async () => {
  // The fixed agent retries a failed notification once. Two failures in a row
  // still break check-1, which the broken agent's search never ran: each pair
  // contains one of its findings.
  const broken = await search("broken", 256, load(CANARY));
  const fixed = await search("fixed", 256, load(CANARY));
  const change = compareSearches(broken, fixed);
  assert.equal(change.verdict, "passed");
  assert.deepEqual([change.new, change.unsearched, change.lost], [[], [], []]);
  assert.deepEqual(
    change.masked.map((m) => [m.by, m.before, m.issues]),
    [
      [[1], "not run", ["check-1"]],
      [[1], "not run", ["check-1"]],
      [[2], "not run", ["check-1"]],
      [[2], "not run", ["check-1"]],
    ],
  );
  assert.deepEqual(sets(change.fixed), ["fail notify 1", "timeout notify 1"]);
  assert.equal(
    searchLines(change)[1],
    "  masked finding-1: fail on notify #1 by agent then fail on notify #2 by agent (by finding-1 before): check-1",
  );
  // A masked finding that breaks a check none of its earlier findings broke
  // leaves the comparison incomplete.
  const first = fixed.candidates.find((c) => c.verdict === "violation");
  const other = rebuilt(fixed, {
    candidates: fixed.candidates.map((c) => (c === first ? edited(c, { issues: ["check-2"] }) : c)),
  });
  const hidden = compareSearches(broken, other);
  assert.equal(hidden.verdict, "incomplete");
  assert.deepEqual(hidden.reasons, ["1 later finding breaks another check than the findings that hid it"]);
  // Every earlier finding inside the set counts: one on the second call that
  // broke check-2 explains it.
  const second = new Candidate(
    [new Fault("notify", "fail", "agent", null, 2)],
    "violation",
    ["check-2"],
    [],
    new Treatments(0, 1, 0),
  );
  const both = rebuilt(broken, { candidates: [...broken.candidates, second] });
  const explained = compareSearches(both, other);
  assert.deepEqual(explained.masked[0]?.by, [1, 3]);
  assert.deepEqual([explained.verdict, explained.reasons], ["passed", []]);
});

test("a masked finding of another check is a reason but a new one fails", async () => {
  // Fixing the in-flight agent exposes four pairs the broken agent's search
  // skipped, which break check-1 where its findings broke check-4, and two
  // findings on a call it never made.
  const change = compareSearches(
    await search("broken", 256, load(INFLIGHT)),
    await search("fixed", 256, load(INFLIGHT)),
  );
  assert.equal(change.verdict, "violation");
  assert.deepEqual(sets(change.new), ["fail refund_status 1", "timeout refund_status 1"]);
  assert.deepEqual(
    change.masked.map((m) => m.by),
    [[1], [1], [2], [2]],
  );
  assert.deepEqual(change.reasons, ["4 later findings break another check than the findings that hid them"]);
});

test("a known fault set that breaks another check is new", async () => {
  const broken = await search("broken", 256, load(CANARY));
  const first = broken.candidates.find((c) => c.verdict === "violation");
  const more = rebuilt(broken, {
    candidates: broken.candidates.map((c) => (c === first ? edited(c, { issues: ["check-1", "check-2"] }) : c)),
  });
  const change = compareSearches(broken, more);
  assert.equal(change.verdict, "violation");
  assert.deepEqual(
    change.new.map((c) => [c.before, c.issues]),
    [["violation", ["check-1", "check-2"]]],
  );
  assert.equal(change.persisting.length, 1);
  // Negative control: breaking fewer checks is still the known finding.
  const fewer = compareSearches(more, broken);
  assert.deepEqual([fewer.verdict, fewer.persisting.length, fewer.new], ["passed", 2, []]);
});

test("a finding the earlier search could not reach is unsearched", async () => {
  const shallow = await search("fixed", 256, load(INFLIGHT), 1);
  const deep = await search("fixed", 256, load(INFLIGHT));
  const change = compareSearches(shallow, deep);
  assert.equal(change.verdict, "incomplete");
  const pairs = [
    "fail refund 1 + fail refund 2",
    "fail refund 1 + timeout refund 2",
    "timeout refund 1 + fail refund 2",
    "timeout refund 1 + timeout refund 2",
  ];
  assert.deepEqual(sets(change.unsearched), pairs);
  assert.deepEqual([change.new, change.persisting.length], [[], 2]);
  assert.deepEqual(change.reasons, [
    "the earlier search could not cover 4 later findings: explore the baseline again with the same depth, budget and kinds",
  ]);
  // Negative control: had the earlier search gone as deep, they are new.
  const deeper = rebuilt(shallow, { depth: 2 });
  assert.equal(compareSearches(deeper, deep).new.length, 4);
  // An earlier candidate that did not finish could not be extended: the
  // findings that contain it are unsearched, the others stay new.
  const stalled = rebuilt(deeper, {
    candidates: deeper.candidates.map((c) =>
      named(c.faults) === "fail refund 1" ? edited(c, { verdict: "incomplete" }) : c,
    ),
  });
  const split = compareSearches(stalled, deep);
  assert.deepEqual(sets(split.unsearched), pairs.slice(0, 2));
  assert.equal(split.new.length, 2);
  // So is a finding whose own set the earlier search left incomplete.
  const pair = deep.candidates.find((c) => c.faults.length === 2) as Candidate;
  const ran = rebuilt(deeper, {
    candidates: [...deeper.candidates, new Candidate(pair.faults, "incomplete", [])],
  });
  assert.deepEqual(
    compareSearches(ran, deep).unsearched.map((c) => c.before),
    ["incomplete"],
  );
  // And one with a kind the earlier search had not registered.
  const [head, tail] = pair.faults as [Fault, Fault];
  const custom = new Fault(tail.operation, "cut", tail.agent, tail.after, tail.invocation);
  const cut = rebuilt(deep, {
    candidates: deep.candidates.map((c) => (c === pair ? edited(c, { faults: [head, custom] }) : c)),
    kinds: ["cut"],
  });
  assert.deepEqual(sets(compareSearches(deeper, cut).unsearched), ["fail refund 1 + cut refund 2"]);
  const known = rebuilt(deeper, { kinds: ["cut"] });
  assert.deepEqual(compareSearches(known, cut).unsearched, []);
});

test("a call the later search makes only sometimes is lost", async () => {
  // Every second request of the fixed agent goes to the new payments API, so
  // the refund the broken agent's search placed faults on varies.
  const broken = await search("broken", 256, load(ROLLOUT));
  const fixed = await search("fixed", 256, load(ROLLOUT));
  const directory = scratch();
  try {
    const change = reportSearchComparison(broken, fixed, directory);
    assert.equal(change.verdict, "incomplete");
    assert.deepEqual(change.lost, [{ faults: [], operation: "issue_refund", agent: "agent", invocation: 1, trials: 1 }]);
    assert.deepEqual(change.reasons, ["1 call that the earlier search covered now varies"]);
    assert.deepEqual(searchLines(change).slice(-2), [
      "  lost: issue_refund #1 by agent (made in only 1 later trial)",
      "  1 call that the earlier search covered now varies",
    ]);
    const xml = readFileSync(join(directory, "changes.xml"), "utf8");
    assert.match(xml, /<testsuite name="canary-rollout" tests="8" failures="0" errors="2" skipped="4">/);
    assert.deepEqual(
      [...xml.matchAll(/<(?:error|skipped|failure) message="([a-z]+)"/g)].map((m) => m[1]),
      ["incomplete", "masked", "masked", "masked", "masked", "lost"],
    );
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
  // A call counts after the same fault set: one the earlier search extended,
  // not one it found.
  const after = (name: string): number => broken.candidates.findIndex((c) => named(c.faults) === name) + 1;
  const extended = rebuilt(broken, { varied: [new VariedCall(after("fail issue_refund 1"), "notify", "agent", 1, 1)] });
  assert.deepEqual(compareSearches(broken, extended).lost, [
    {
      faults: [{ operation: "issue_refund", kind: "fail", agent: "agent", invocation: 1 }],
      operation: "notify",
      agent: "agent",
      invocation: 1,
      trials: 1,
    },
  ]);
  const found = rebuilt(broken, { varied: [new VariedCall(after("fail notify 1"), "notify", "agent", 2, 1)] });
  assert.deepEqual(compareSearches(broken, found).lost, []);
});

test("a call the later agent no longer makes is not lost", async () => {
  // The v1 checks judge the end state, which the broken in-flight agent keeps
  // without its status read; its findings on that read are unresolved.
  const end = load(join(ROOT, "experiments/attempts/inflight-v1.json"), (d) => {
    d["apiVersion"] = "perturb.dev/v3alpha1";
  });
  const change = compareSearches(await search("fixed", 256, end, 1), await search("broken", 256, end, 1));
  assert.deepEqual([change.verdict, change.lost, change.new], ["passed", [], []]);
  assert.deepEqual(
    change.unresolved.map((c) => [c.faults[0]?.["operation"], c.after]),
    [
      ["refund_status", "not run"],
      ["refund_status", "not run"],
    ],
  );
});

test("a cut later search cannot vouch for what it did not run", async () => {
  const change = compareSearches(await search("broken"), await search("broken", 2));
  assert.equal(change.verdict, "incomplete");
  assert.deepEqual([change.new, change.persisting], [[], []]);
  assert.deepEqual(
    change.unresolved.map((c) => [c.faults, c.after]),
    [[[LOST], "not run"]],
  );
  assert.deepEqual(change.reasons, ["the budget or a stop ended the later search"]);
  // Negative control: the same search with the budget it needs is complete.
  assert.deepEqual(compareSearches(await search("broken"), await search("fixed")).reasons, []);
});

test("a later control that fails fails the comparison", async () => {
  const strict = plan((d) => {
    d["checks"] = [{ kind: "max", metric: "refunds", limit: 0 }];
  });
  const failing = await search("fixed", 256, strict);
  assert.deepEqual([failing.control, failing.candidates.length], ["violation", 0]);
  const change = compareSearches(failing, failing);
  assert.equal(change.verdict, "violation");
  assert.deepEqual(change.reasons, ["the later control is violation: the control must pass to explore"]);
});

test("searches of different definitions are refused", async () => {
  const seeded = await search(
    "fixed",
    256,
    plan((d) => {
      d["seed"] = 43;
    }),
  );
  const plain = await search("fixed");
  assert.throws(() => compareSearches(plain, seeded), /same executable experiment definition/);
});

test("the report fails a new finding in JUnit and never mixes folders", async () => {
  const fixed = await search("fixed");
  const broken = await search("broken");
  const directory = scratch();
  try {
    const changes = join(directory, "changes");
    const change = reportSearchComparison(fixed, broken, changes);
    const written = JSON.parse(readFileSync(join(changes, "changes.json"), "utf8")) as unknown;
    assert.deepEqual(written, JSON.parse(JSON.stringify(change)));
    const xml = readFileSync(join(changes, "changes.xml"), "utf8");
    assert.match(xml, /<testsuite name="refund-gate" tests="2" failures="1" errors="0" skipped="0">/);
    assert.match(
      xml,
      /<testcase classname="refund" name="response_loss on issue_refund #1 by agent"><failure message="new">/,
    );
    assert.deepEqual(searchLines(change).slice(1), [
      "  new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1",
    ]);
    const searched = join(directory, "search");
    reportExploration(broken, searched);
    assert.throws(() => reportSearchComparison(fixed, broken, searched), /holds explore\.json/);
    // Another kind of output in a reused folder removes the stale comparison.
    reportExploration(broken, changes);
    assert.equal(existsSync(join(changes, "changes.json")), false);
    assert.equal(existsSync(join(changes, "changes.xml")), false);
    assert.equal(existsSync(join(changes, "changes.html")), false);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

/** The changes.json a written changes.html embeds. */
function embedded(path: string): unknown {
  assert.ok(existsSync(path));
  const page = readFileSync(path, "utf8");
  const marker = '<script type="application/json" id="perturb-data">';
  assert.equal(page.split(marker).length, 2);
  assert.equal(page.includes("__PERTURB_DATA__"), false);
  const start = page.indexOf(marker) + marker.length;
  return JSON.parse(page.slice(start, page.indexOf("</script>", start))) as unknown;
}

test("the comparison page embeds the document it states", async () => {
  const fixed = await search("fixed");
  const broken = await search("broken");
  const directory = scratch();
  try {
    const change = reportSearchComparison(fixed, broken, join(directory, "changes"));
    assert.deepEqual(embedded(join(directory, "changes", "changes.html")), JSON.parse(JSON.stringify(change)));
    // Negative control: another comparison embeds another document.
    const other = reportSearchComparison(broken, fixed, join(directory, "other"));
    assert.notDeepEqual(JSON.parse(JSON.stringify(other)), JSON.parse(JSON.stringify(change)));
    assert.deepEqual(embedded(join(directory, "other", "changes.html")), JSON.parse(JSON.stringify(other)));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

/** The junit.xml reportExploration writes: its tests, failures, errors and skipped, then each testcase. */
function junit(exploration: Exploration): { counts: string; cases: string[] } {
  const directory = scratch();
  try {
    reportExploration(exploration, directory);
    const path = join(directory, "junit.xml");
    assert.ok(existsSync(path));
    const xml = readFileSync(path, "utf8");
    const head = /<testsuite name="[^"]*" tests="(\d+)" failures="(\d+)" errors="(\d+)" skipped="(\d+)">/.exec(xml);
    assert.ok(head, xml);
    const cases = [
      ...xml.matchAll(
        /<testcase classname="[^"]*" name="([^"]*)"(?: \/>|><(\w+) message="([^"]*)"(?: \/>|>([^<]*)<\/\w+>)<\/testcase>)/g,
      ),
    ].map(([, name, tag, message, text]) => (tag === undefined ? String(name) : `${name} ${tag} ${message}: ${text ?? ""}`));
    return { counts: head.slice(1).join(" "), cases };
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

test("an exploration report fails each finding in JUnit", async () => {
  assert.deepEqual(junit(await search("broken")), {
    counts: "2 1 0 0",
    cases: ["search", "response_loss on issue_refund #1 by agent failure finding-1.json: check-1"],
  });
  // Negative control: the fixed agent passes every candidate, and nothing fails.
  assert.deepEqual(junit(await search("fixed")), { counts: "1 0 0 0", cases: ["search"] });
});

test("an exploration JUnit errs when the search cannot vouch", async () => {
  const fixed = await search("fixed");
  const cut = await search("broken", 2);
  const b = fixed.boundary as Boundary;
  const sized = new Exploration(
    fixed.design,
    fixed.variant,
    fixed.depth,
    fixed.budget,
    fixed.control,
    fixed.candidates,
    false,
    fixed.varied,
    new Boundary(
      b.baseline,
      b.extended,
      b.calls,
      b.eligible,
      b.attempted,
      b.passed,
      b.violation,
      b.incomplete,
      b.ineffective,
      b.exposed,
      b.incompatible,
      b.superset,
      b.varied,
      b.budget,
      b.stopped,
      1,
      b.alone,
      b.combined,
    ),
    fixed.baseline,
    fixed.registered,
    fixed.manifest,
  );
  const still = rebuilt(fixed, { candidates: fixed.candidates.map((c) => edited(c, { verdict: "ineffective" })) });
  const stalled = rebuilt(fixed, { candidates: fixed.candidates.map((c) => edited(c, { verdict: "incomplete" })) });
  const empty = rebuilt(fixed, { candidates: [] });
  const failing = await search(
    "fixed",
    256,
    plan((d) => {
      d["checks"] = [{ kind: "max", metric: "refunds", limit: 0 }];
    }),
  );
  for (const [e, reason] of [
    [cut, "the budget or a stop ended the search"],
    [sized, "the size of explore.json ended the search"],
    [still, "every candidate changed nothing"],
    [stalled, `${fixed.candidates.length} candidates did not finish with evidence`],
    [empty, "the search ran no candidate"],
  ] as const) {
    assert.deepEqual(junit(e), { counts: "1 0 1 0", cases: [`search error incomplete: ${reason}`] });
  }
  assert.deepEqual(junit(failing), {
    counts: "1 1 0 0",
    cases: ["search failure violation: the control is violation: the control must pass to explore"],
  });
  // Negative control: a complete search vouches, and the report fails exactly
  // when the command lines exit 1 and errs whenever they exit 3.
  assert.deepEqual(junit(fixed), { counts: "1 0 0 0", cases: ["search"] });
  for (const e of [await search("broken"), fixed, cut, sized, still, stalled, empty, failing]) {
    const [, failures, errors] = junit(e).counts.split(" ");
    assert.equal(failures !== "0", e.verdict === "violation", e.verdict);
    assert.equal(errors !== "0", e.verdict === "incomplete", e.verdict);
  }
});

/**
 * A search of an agent that looks looks times, then tells, and tells again up
 * to retries times while telling fails, or shaken times once a look failed,
 * for a definition whose fail on tell lasts two calls.
 */
function told(looks: number, retries: number, shaken = retries): Promise<Exploration> {
  const design = Experiment.parse({
    apiVersion: "perturb.dev/v3alpha1",
    name: "told",
    target: "probe",
    hypothesis: "A failed tell is told again.",
    trials: 1,
    seed: 0,
    faults: [
      { operation: "look", kind: "fail" },
      { operation: "tell", kind: "fail", limit: 2 },
    ],
    checks: [{ kind: "min", metric: "told", limit: 1 }],
  });
  const attempt = async (work: () => Promise<unknown>): Promise<boolean> => {
    try {
      await work();
      return true;
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
      return false;
    }
  };
  return explore(
    design,
    async (s) => {
      let tries = retries;
      for (let i = 0; i < looks; i += 1) {
        if (!(await attempt(() => s.call("look", async () => undefined)))) tries = shaken;
      }
      for (let i = 0; i <= tries; i += 1) {
        if (await attempt(() => s.call("tell", async () => undefined))) return { told: 1 };
      }
      return { told: 0 };
    },
    { target: "probe", operations: { look: "call", tell: "call" } },
  );
}

test("a failure that lasts is masked by the fail it contains", async () => {
  // #76: the agent that never tells again fails the fail at its tell, so its
  // search skips the failure that lasts from that call; the agent that tells
  // again passes that fail and fails the failure that lasts, which the
  // comparison takes as masked, not new.
  const lasting = [new Fault("tell", "fail", "agent", null, null, 10000, 1, 256, 2)];
  const change = compareSearches(await told(0, 0), await told(0, 1));
  const masked = change.masked.filter((m) => JSON.stringify(m.faults) === JSON.stringify(lasting.map(exact)));
  assert.equal(masked.length, 1);
  assert.deepEqual(masked[0]?.by, [1]);
  assert.deepEqual(change.new, []);
  assert.equal(change.verdict, "passed");
  // Negative control: an earlier agent that looked first listed its tell at
  // call 2, so it never skipped a failure that lasts from call 1.
  const moved = compareSearches(await told(1, 0), await told(0, 1));
  assert.deepEqual(
    moved.new.map((m) => m.faults),
    [lasting.map(exact)],
  );
  assert.equal(moved.verdict, "violation");
});

test("a failure that lasts after a fault is masked by the fail it contains", async () => {
  // #76: after a failed look the earlier agent never tells again, so its
  // search finds the fail at its tell there and skips the failure that lasts
  // from that call; the later agent tells once more and fails only the failure
  // that lasts, found after the same look.
  const change = compareSearches(await told(1, 2, 0), await told(1, 2, 1));
  const lasting = exact(new Fault("tell", "fail", "agent", null, null, 10000, 2, 256, 2));
  assert.deepEqual(
    change.masked.map((m) => [m.faults, m.by]),
    [
      [[exact(new Fault("look", "fail", "agent", null, 1)), lasting], [1]],
      [[exact(new Fault("look", "timeout", "agent", null, 1)), lasting], [3]],
    ],
  );
  assert.deepEqual(change.new, []);
  assert.equal(change.verdict, "passed");
});
