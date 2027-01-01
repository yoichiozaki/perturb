/**
 * The host command line a team runs on its own harness (#73, ADR 0057), as
 * test_host.py and HostTests.cs run the other two: the shared arguments of
 * conformance/host.json, then each command on the shop harness's cases.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { EOL, tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, test } from "node:test";
import { pathToFileURL } from "node:url";

import { PROG, runHost } from "../src/host.js";
import { ValidationError, attach, readExploration, type Harness } from "../src/index.js";
import { Clerk, Raising, Shop, cased, shop } from "./shop.js";
import { ROOT } from "./support.js";

interface Case {
  readonly name: string;
  readonly args: readonly string[];
  readonly exit: number;
  readonly stdout?: string;
  readonly error?: string;
  readonly parser?: string;
}

const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "host.json"), "utf8")) as {
  readonly variants: readonly string[];
  readonly cases: readonly Case[];
};
const DIST = join(ROOT, "typescript", "dist");
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-host-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));
let made = 0;

/** A folder of its own for a test, removed with the others at the end. */
function folder(): string {
  const path = join(SCRATCH, String(++made));
  mkdirSync(path);
  return path;
}

type Build = (variant: string) => Harness<Shop, Clerk> | Promise<Harness<Shop, Clerk>>;

const factory: Build = (variant) => cased({ retries: variant === "naive" });
/** Harnesses whose searches can be resumed: each variant is a workload. */
const stating: Build = (variant) => cased({ retries: variant === "naive", workload: `agent-1/${variant}` });

/** Run the host; its exit code, standard output and error. */
async function host(
  args: readonly string[],
  build: Build = factory,
  variants: readonly string[] = VECTORS.variants,
): Promise<{ readonly code: number; readonly out: string; readonly err: string }> {
  let [out, err] = ["", ""];
  const code = await runHost(build, {
    variants,
    args,
    stdout: { write: (text) => void (out += text) },
    stderr: { write: (text) => void (err += text) },
  });
  return { code, out, err };
}

function read(...path: string[]): Record<string, unknown> {
  return JSON.parse(readFileSync(join(...path), "utf8")) as Record<string, unknown>;
}

describe("the host reads the shared arguments", () => {
  for (const item of VECTORS.cases) {
    test(item.name, async () => {
      const [cwd, place] = [process.cwd(), folder()];
      process.chdir(place);
      try {
        const { code, out, err } = await host(item.args);
        assert.equal(code, item.exit, `${out}\n${err}`);
        if (item.stdout !== undefined) assert.ok(out.includes(item.stdout), out);
        if (item.error !== undefined) assert.ok(err.includes(item.error), err);
        if (item.parser !== undefined) {
          assert.equal(err.trimEnd().split("\n").at(-1), `${item.parser}: error: ${item.error}`);
        }
        assert.deepEqual(readdirSync(place), []);
      } finally {
        process.chdir(cwd);
      }
    });
  }
});

describe("explore", () => {
  test("writes a folder per case and reports progress", async () => {
    const found = join(folder(), "found");
    const { code, out, err } = await host(["explore", "--out", found]);
    assert.equal(code, 1);
    assert.ok(out.startsWith("Perturb explored 2 cases of shop (naive): violation.\n"), out);
    assert.ok(out.endsWith(`\n${found}\n`), out);
    for (const name of ["charge", "again"]) {
      assert.ok(existsSync(join(found, name, "explore.json")));
      assert.ok(existsSync(join(found, name, "finding-1.json")));
    }
    assert.ok(!existsSync(join(found, "explore.json")));
    // A line for every tenth candidate of each case, on standard error.
    assert.ok(err.includes("perturb-host: charge: 10 candidates\n"), err);
    assert.ok(err.includes("perturb-host: again: 10 candidates\n"), err);
    assert.ok(!err.includes("perturb-host: charge: 1 candidates"), err);
  });

  test("searches only the named cases, with the manifest", async () => {
    const found = folder();
    const args = ["--case", "again", "--variant", "fixed", "--manifest", "model=scripted", "--minutes", "5"];
    const { code, err } = await host(["explore", ...args, "--out", found]);
    assert.equal(code, 0, err);
    assert.deepEqual(readdirSync(found), ["again"]);
    assert.equal((read(found, "again", "explore.json")["manifest"] as Record<string, string>)["model"], "scripted");
    assert.match(err, /^perturb-host: again: 10 candidates, [45]\.[0-9] minutes left\n/);
  });

  test("searches as deep and as far as it is told", async () => {
    const found = folder();
    await host(["explore", "--case", "charge", "--depth", "1", "--budget", "3", "--out", found]);
    const search = readExploration(join(found, "charge", "explore.json"));
    assert.deepEqual([search.depth, search.budget, search.candidates.length], [1, 3, 3]);
  });

  test("refuses a folder that holds another record, before it searches", async () => {
    const found = folder();
    mkdirSync(join(found, "again"));
    writeFileSync(join(found, "again", "run.json"), "{}");
    const { code, err } = await host(["explore", "--out", found]);
    assert.equal(code, 2);
    assert.equal(err, `perturb-host: ${join(found, "again")} holds run.json; write the exploration to another folder\n`);
  });
});

describe("accept", () => {
  test("writes a complete search as the baseline", async () => {
    const baseline = join(folder(), "baseline");
    // Known findings are accepted too: the gate fails only on a new one.
    const { code, out } = await host(["accept", "--baseline", baseline]);
    assert.equal(code, 0);
    assert.ok(out.endsWith(`Accepted: ${baseline}\n`), out);
    assert.ok(existsSync(join(baseline, "again", "finding-1.json")));
  });

  test("refuses an incomplete search", async () => {
    const place = folder();
    const baseline = join(place, "baseline");
    const short = await host(["accept", "--baseline", baseline, "--budget", "1"]);
    assert.equal(short.code, 3);
    const refused = `Not accepted: the search is not complete, so nothing was written to ${baseline}.\n`;
    assert.ok(short.out.endsWith(refused), short.out);
    assert.ok(!existsSync(baseline));
    const stop = join(place, "stop");
    writeFileSync(stop, "");
    const stopped = await host(["accept", "--baseline", baseline, "--stop-file", stop]);
    assert.equal(stopped.code, 3);
    assert.ok(stopped.out.includes("the search was stopped before the control finished"), stopped.out);
    assert.ok(!existsSync(baseline));
  });

  test("refuses a failed control as a violation", async () => {
    const baseline = join(folder(), "baseline");
    const { code, out } = await host(["accept", "--baseline", baseline], () => cased({ clerk: Raising }));
    assert.equal(code, 1);
    assert.ok(out.includes("the agent did not pass without faults"), out);
    assert.ok(!existsSync(baseline));
  });
});

describe("gate", () => {
  test("compares each case with the baseline", async (t) => {
    const place = folder();
    const [baseline, gate, summary] = ["baseline", "gate", "summary.md"].map((name) => join(place, name)) as [
      string,
      string,
      string,
    ];
    assert.equal((await host(["accept", "--baseline", baseline, "--variant", "fixed"])).code, 0);
    writeFileSync(summary, "# Job\n");
    const before = process.env["GITHUB_STEP_SUMMARY"];
    t.after(() => {
      if (before === undefined) delete process.env["GITHUB_STEP_SUMMARY"];
      else process.env["GITHUB_STEP_SUMMARY"] = before;
    });
    process.env["GITHUB_STEP_SUMMARY"] = summary;
    const naive = await host(["gate", "--baseline", baseline, "--out", gate]);
    assert.equal(naive.code, 1);
    const lines = naive.out.trimEnd().split("\n");
    assert.equal(
      lines[0],
      "charge fixed to naive: violation; 1 new, 0 persisting, 0 moved, 0 masked, 0 unsearched, 0 fixed, " +
        "0 unresolved, 0 lost",
    );
    assert.ok(naive.out.includes("  new finding-1: response_loss on charge #1 by shop (before: passed): "), naive.out);
    assert.equal(lines.at(-1), join(gate, "changes"));
    for (const name of ["charge", "again"]) {
      assert.ok(existsSync(join(gate, "search", name, "explore.json")));
      assert.ok(existsSync(join(gate, "changes", name, "changes.json")));
    }
    const published = readFileSync(summary, "utf8");
    assert.ok(
      published.startsWith("# Job\n## Perturb gate: shop naive: violation\n\n```text\ncharge fixed to naive"),
      published,
    );
    assert.ok(published.endsWith("```\n\n"), published);
    // The fixed agent against its own baseline: nothing new.
    const fixed = await host(["gate", "--baseline", baseline, "--variant", "fixed", "--out", gate]);
    assert.equal(fixed.code, 0, fixed.out);
  });

  test("refuses a baseline that does not match the cases", async () => {
    const place = folder();
    const [baseline, gate] = [join(place, "baseline"), join(place, "gate")];
    await host(["accept", "--baseline", baseline, "--case", "charge"]);
    const short = await host(["gate", "--baseline", baseline, "--out", gate]);
    assert.equal(short.code, 2);
    assert.ok(short.err.includes(`The baseline ${baseline} has no search of case 'again'; run accept first`), short.err);
    assert.ok(!existsSync(gate));
    // Only the named case is compared, once however often it is named.
    const named = await host(["gate", "--baseline", baseline, "--case", "charge", "--case", "charge", "--out", gate]);
    assert.ok(named.out.startsWith("charge naive to naive: passed; 0 new, 1 persisting,"), named.out);
    assert.equal(named.out.split("\n").filter((line) => line.startsWith("charge ")).length, 1);
    assert.equal(named.code, 0);
    mkdirSync(join(baseline, "refund"));
    writeFileSync(join(baseline, "refund", "explore.json"), readFileSync(join(baseline, "charge", "explore.json")));
    const foreign = await host(["gate", "--baseline", baseline, "--case", "charge"]);
    assert.equal(foreign.code, 2);
    assert.ok(foreign.err.includes("The baseline holds case 'refund', which the harness does not state"), foreign.err);
    writeFileSync(join(baseline, "explore.json"), "{}");
    const evidence = await host(["accept", "--baseline", baseline]);
    assert.equal(evidence.code, 2);
    assert.ok(evidence.err.includes("holds explore.json; a baseline holds one folder per case"), evidence.err);
  });
});

test("proposal work bounds explore, accept and gate", async () => {
  const place = folder();
  const [cut, baseline, gate] = [join(place, "cut"), join(place, "baseline"), join(place, "gate")];
  const one = ["--case", "again", "--variant", "fixed"];
  const limited = [...one, "--work", "1"];
  const { code, out, err } = await host(["explore", ...limited, "--out", cut], stating);
  assert.equal(code, 3, err);
  assert.ok(out.includes("the proposal budget ran out"), out);
  const saved = join(cut, "again", "explore.json");
  const found = readExploration(saved);
  assert.deepEqual([found.work, found.halt], [1, "work"]);
  assert.equal((await host(["accept", ...limited, "--baseline", baseline], stating)).code, 3);
  const resume = ["accept", ...one, "--resume", saved, "--baseline", baseline];
  assert.equal((await host(resume, stating)).code, 3);
  assert.ok(!existsSync(baseline));
  assert.equal((await host([...resume, "--work=1000000"], stating)).code, 0);
  assert.equal((await host(["gate", ...limited, "--baseline", baseline, "--out", gate], stating)).code, 3);
  const after = read(gate, "changes", "again", "changes.json")["after"] as Record<string, unknown>;
  assert.deepEqual([after["work"], after["halt"]], [1, "work"]);
});

test("explore and accept resume a cut of the same workload", async () => {
  const place = folder();
  const record = (name: string): string => readFileSync(join(place, name, "again", "explore.json"), "utf8");
  const one = ["--case", "again", "--variant", "fixed"];
  const saved = join(place, "cut", "again", "explore.json");
  const resume = [...one, "--parallel", "4", "--resume", saved];
  assert.equal((await host(["explore", ...one, "--out", join(place, "serial")], stating)).code, 0);
  assert.equal((await host(["explore", ...one, "--budget", "3", "--out", join(place, "cut")], stating)).code, 3);
  // One case that is named twice is one case.
  const twice = ["explore", "--case", "again", ...resume, "--out", join(place, "resumed")];
  assert.equal((await host(twice, stating)).code, 0);
  assert.equal((await host(["accept", ...resume, "--baseline", join(place, "baseline")], stating)).code, 0);
  assert.equal(record("resumed"), record("serial"));
  assert.equal(record("baseline"), record("serial"));
  const refused = join(place, "refused");
  for (const [args, message] of [
    [[...resume, "--depth", "1"], "depth"],
    [[...resume, "--manifest", "model=other"], "entries differ: model"],
    [[...resume, "--manifest", "harness.workload=x"], "harness.workload"],
    [["--case", "charge", ...resume.slice(2)], "entries differ: harness.prompt"],
    [["--case", "again", "--variant", "naive", "--resume", saved], "entries differ: harness.workload"],
  ] as const) {
    for (const command of [["explore", "--out"], ["accept", "--baseline"]]) {
      const { code, err } = await host([...command, refused, ...args], stating);
      assert.equal(code, 2, err);
      assert.ok(err.includes(message), err);
      assert.ok(!existsSync(refused));
    }
  }
  const unstated = await host(["explore", ...resume, "--out", refused]);
  assert.equal(unstated.code, 2);
  assert.ok(unstated.err.includes("Resume needs the harness's workload"), unstated.err);
  assert.ok(!existsSync(refused));
});

test("the gate refuses to resume even a matching search", async () => {
  const place = folder();
  const [baseline, cut, gate] = [join(place, "baseline"), join(place, "cut"), join(place, "gate")];
  const one = ["--case", "again", "--variant", "fixed"];
  assert.equal((await host(["accept", ...one, "--baseline", baseline], stating)).code, 0);
  assert.equal((await host(["explore", ...one, "--budget", "3", "--out", cut], stating)).code, 3);
  // The arms may be those of an earlier agent, or the baseline's own.
  for (const source of [cut, baseline]) {
    const saved = join(source, "again", "explore.json");
    const args = ["gate", ...one, "--baseline", baseline, "--resume", saved, "--out", gate];
    const { code, err } = await host(args, stating);
    assert.equal(code, 2);
    assert.ok(err.endsWith(`perturb-host: error: unrecognized arguments: --resume ${saved}\n`), err);
    assert.ok(!existsSync(gate));
  }
  // Without --resume, the same gate runs its own arms and passes.
  const own = await host(["gate", ...one, "--baseline", baseline, "--out", gate], stating);
  assert.equal(own.code, 0, own.err);
});

test("reproduce runs a finding with its case's prompt", async () => {
  const place = folder();
  const found = join(place, "found");
  await host(["explore", "--case", "again", "--out", found]);
  const finding = join(found, "again", "finding-1.json");
  const definition = read(finding);
  assert.equal(definition["name"], "again-finding-1");
  const out = join(place, "out");
  const prompts: string[] = [];
  const naive = await host(["reproduce", finding, "--out", out], () =>
    cased({
      send: (agent, prompt) => {
        prompts.push(prompt);
        return agent.run(prompt);
      },
    }),
  );
  assert.equal(naive.code, 1);
  assert.ok(naive.out.startsWith("shop naive: violation\n"), naive.out);
  assert.ok(naive.out.endsWith(`\n${out}\n`), naive.out);
  assert.deepEqual([...new Set(prompts)], ["Charge order o-1 again"]);
  assert.ok(existsSync(join(out, "run.json")));
  const fixed = await host(["reproduce", finding, "--variant", "fixed", "--out", out]);
  assert.deepEqual([fixed.code, fixed.out.split("\n")[0]], [0, "shop fixed: passed"]);
  const other = join(place, "other.json");
  // No case is named, or what names one is not a finding of it.
  for (const text of [
    JSON.stringify({ ...definition, name: "refund-finding-1" }),
    JSON.stringify({ ...definition, name: "again-finding-" }),
    JSON.stringify({ ...definition, name: 7 }),
    "[]",
    "null",
    "{",
  ]) {
    writeFileSync(other, text);
    const refused = await host(["reproduce", other]);
    assert.equal(refused.code, 2, text);
    assert.equal(refused.err, `perturb-host: ${other} names no case of this harness; its cases are charge, again\n`);
  }
  // A definition is read as the command line reads one: at most 64 KiB.
  const big = join(place, "big.json");
  writeFileSync(big, `${" ".repeat(65536)}{}`);
  const large = await host(["reproduce", big]);
  assert.deepEqual([large.code, large.err], [2, `perturb-host: ${big} exceeds 64 KiB\n`]);
});

describe("Ctrl+C", () => {
  /** A case of the shop whose clerk runs pressed, with the number of the request, before it works. */
  const pressing =
    (pressed: (request: number) => void): Build =>
    () => {
      let requests = 0;
      const harness = shop({
        retries: false,
        send: (agent, prompt) => {
          pressed((requests += 1));
          return agent.run(prompt);
        },
      });
      harness.case("charge", "Charge order o-1");
      return harness;
    };
  const press = (): void => void process.emit("SIGINT", "SIGINT");

  test("stops a search at the next operation and keeps its evidence", async () => {
    const found = folder();
    const listeners = process.listenerCount("SIGINT");
    const { code, err } = await host(["explore", "--out", found], pressing((request) => request === 3 && press()));
    assert.equal(code, 3);
    assert.equal(err, `${PROG}: stopping at the next operation; press Ctrl+C again to cancel\n`);
    const search = readExploration(join(found, "charge", "explore.json"));
    assert.equal(search.control, "passed");
    assert.ok(!search.complete && (search.boundary?.stopped ?? 0) > 0);
    // The next Ctrl+C is the program's own again.
    assert.equal(process.listenerCount("SIGINT"), listeners);
  });

  test("pressed again, cancels the search and writes nothing", async () => {
    const found = folder();
    const twice = pressing((request) => {
      if (request !== 3) return;
      press();
      press();
    });
    const { code, out, err } = await host(["explore", "--out", found], twice);
    assert.deepEqual([code, out], [3, ""]);
    assert.ok(err.endsWith(`${PROG}: cancelled; no record written\n`), err);
    assert.deepEqual(readdirSync(found), []);
  });

  test("cancels another command at once, whatever it waits for", async () => {
    const hung = (): Harness<Shop, Clerk> =>
      attach<Shop, Clerk>(
        () => {
          press();
          return new Promise<Clerk>(() => {});
        },
        { environment: () => new Shop(), send: (agent, prompt) => agent.run(prompt) },
      );
    const builds: Build[] = [
      hung,
      () => {
        press();
        return new Promise<Harness<Shop, Clerk>>(() => {});
      },
    ];
    for (const build of builds) {
      const { code, out, err } = await host(["capabilities"], build);
      assert.deepEqual([code, out, err], [3, "", `${PROG}: cancelled; no record written\n`]);
    }
    const place = folder();
    const deadlineMs = 2000;
    await host(["explore", "--case", "charge", "--out", join(place, "found")], () => cased({ deadlineMs }));
    const waiting = cased({
      deadlineMs,
      send: () => {
        press();
        return new Promise(() => {});
      },
    });
    const finding = join(place, "found", "charge", "finding-1.json");
    const { code, out, err } = await host(["reproduce", finding, "--out", join(place, "out")], () => waiting);
    assert.deepEqual([code, out, err], [3, "", `${PROG}: cancelled; no record written\n`]);
    assert.ok(!existsSync(join(place, "out")));
  });
});

test("a host needs cases and distinct variants", async () => {
  const caseless: Build = () => shop();
  const { code, err } = await host(["explore"], caseless);
  assert.equal(code, 2);
  assert.ok(err.includes("The harness states no case"), err);
  // Capabilities need no case.
  assert.equal((await host(["capabilities"], caseless)).code, 0);
  for (const [variants, message] of [
    [[], /Give the host's variants/],
    ["main", /Give the host's variants/],
    [undefined, /Give the host's variants/],
    [["main", "main"], /named twice/],
    [["Main branch"], /label/],
  ] as const) {
    await assert.rejects(runHost(factory, { variants: variants as unknown as string[], args: ["capabilities"] }), (error) => {
      return error instanceof ValidationError && message.test(error.message);
    });
  }
});

test("a factory's refusal is reported, and its own failure is not hidden", async () => {
  const other = await host(["capabilities"], () => ({}) as Harness<Shop, Clerk>);
  assert.deepEqual([other.code, other.err], [2, "perturb-host: The factory must return a harness from attach\n"]);
  const missing = await host(["capabilities"], () => {
    readFileSync(join(SCRATCH, "missing.key"));
    return factory("naive");
  });
  assert.equal(missing.code, 2);
  assert.match(missing.err, /^perturb-host: ENOENT: .*missing\.key'\n$/);
  const broken = new Error("no such model");
  await assert.rejects(
    host(["capabilities"], () => {
      throw broken;
    }),
    (error) => error === broken,
  );
});

test("a program gives its own arguments and streams", () => {
  const program = join(folder(), "perturb-host.mjs");
  const from = (file: string): string => JSON.stringify(pathToFileURL(join(DIST, file)).href);
  writeFileSync(
    program,
    `import { runHost } from ${from("src/host.js")};
import { cased } from ${from("test/shop.js")};
process.exitCode = await runHost(async () => cased(), { variants: ["main"] });
`,
  );
  const run = (...args: string[]) => spawnSync(process.execPath, [program, ...args], { encoding: "utf8" });
  const text = VECTORS.cases.find((item) => item.name === "the first variant is the default")?.stdout ?? "";
  const found = run("capabilities");
  assert.deepEqual([found.status, found.stdout, found.stderr], [0, text.replaceAll("\n", EOL), ""]);
  const wrong = run("capabilities", "--variant", "other");
  assert.deepEqual([wrong.status, wrong.stdout], [2, ""]);
  const error = `perturb-host capabilities: error: argument --variant: invalid choice: 'other' (choose from main)`;
  assert.ok(wrong.stderr.endsWith(`${EOL}${error}${EOL}`), wrong.stderr);
});
