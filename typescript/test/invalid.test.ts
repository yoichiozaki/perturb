/**
 * The invalid-input matrix of #95: every reader refuses each case of
 * conformance/invalid-inputs.json with exit 2 and writes nothing.
 */

import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { pathToFileURL } from "node:url";

import { ROOT } from "./support.js";

type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
type Edit = {
  set?: string;
  value?: Json;
  remove?: string;
  swap?: string[];
  repeat?: string;
  times?: number;
  wrap?: string;
  text?: string[];
  bytes?: string[];
  append?: string;
  whole?: string;
};
type Case = { name: string; base: string; message?: string; edits: Edit[]; readers?: string[][] };
type Vectors = {
  bases: Record<string, { args?: string[]; exit?: number; file: string }>;
  readers: Record<string, string[][]>;
  cases: Case[];
};

const CLI = join(ROOT, "typescript", "dist", "src", "cli.js");
const VECTORS = JSON.parse(readFileSync(join(ROOT, "conformance", "invalid-inputs.json"), "utf8")) as Vectors;
const TEXTUAL = ["text", "bytes", "append", "whole"];
const SCRATCH = mkdtempSync(join(tmpdir(), "perturb-invalid-"));
after(() => rmSync(SCRATCH, { recursive: true, force: true }));

let runs = 0;

/**
 * One invocation of the command line, in this process: each import of the
 * module under a new query string runs its top level, and so `main`, once.
 * A process per reader spent most of the file's minute starting Node on a
 * loaded runner. The command line writes strings; the test runner's binary
 * reports, which it may flush meanwhile, pass through.
 */
async function perturb(args: string[]): Promise<{ code: number | null; output: string; error: string }> {
  const { argv } = process;
  const cwd = process.cwd();
  const streams = [process.stdout, process.stderr] as const;
  const writes = streams.map((stream) => stream.write);
  const [output, error] = [[], []] as [string[], string[]];
  streams.forEach((stream, index) => {
    const sink = index === 0 ? output : error;
    const write = writes[index] as typeof stream.write;
    stream.write = ((chunk: unknown, ...rest: unknown[]) => {
      if (typeof chunk !== "string") return (write as (...parts: unknown[]) => boolean).call(stream, chunk, ...rest);
      sink.push(chunk);
      return true;
    }) as typeof stream.write;
  });
  process.argv = [argv[0] as string, CLI, ...args];
  process.chdir(SCRATCH);
  try {
    runs += 1;
    await import(`${pathToFileURL(CLI).href}?run=${runs}`);
    return { code: Number(process.exitCode ?? 0), output: output.join(""), error: error.join("") };
  } finally {
    streams.forEach((stream, index) => {
      stream.write = writes[index] as typeof stream.write;
    });
    process.argv = argv;
    process.chdir(cwd);
    process.exitCode = undefined;
  }
}

function compact(document: Json): Buffer {
  return Buffer.from(JSON.stringify(document), "utf8");
}

function parent(document: Json, pointer: string): [Json[] | Record<string, Json>, string | number] {
  const parts = pointer
    .split("/")
    .slice(1)
    .map((part) => (/^\d+$/.test(part) ? Number(part) : part));
  let node = document as Record<string | number, Json>;
  for (const part of parts.slice(0, -1)) node = node[part] as Record<string | number, Json>;
  return [node as Json[] | Record<string, Json>, parts.at(-1) as string | number];
}

/** The base with the case's edits, as the vector file describes them. */
function edited(base: Buffer, edits: readonly Edit[]): Buffer {
  let document = JSON.parse(base.toString("utf8")) as Json;
  let data: Buffer | null = null;
  const at = (node: Json[] | Record<string, Json>, key: string | number): Json =>
    (node as Record<string | number, Json>)[key] as Json;
  const put = (node: Json[] | Record<string, Json>, key: string | number, value: Json): void => {
    (node as Record<string | number, Json>)[key] = value;
  };
  for (const edit of edits) {
    if (!TEXTUAL.some((key) => key in edit)) {
      assert.equal(data, null, "a structural edit follows a textual one");
      const before = compact(document);
      if ("set" in edit) {
        const [node, key] = parent(document, edit.set);
        put(node, key, structuredClone(edit.value ?? null));
      } else if ("remove" in edit) {
        const [node, key] = parent(document, edit.remove);
        if (Array.isArray(node)) node.splice(key as number, 1);
        else {
          assert.ok(key in node, edit.remove);
          delete (node as Record<string, Json>)[key];
        }
      } else if ("swap" in edit) {
        const [one, other] = (edit.swap ?? []).map((pointer) => parent(document, pointer));
        const [a, i] = one!;
        const [b, j] = other!;
        const first = at(a, i);
        put(a, i, at(b, j));
        put(b, j, first);
      } else if ("repeat" in edit) {
        const [node, key] = parent(document, edit.repeat);
        const items = at(node, key) as Json[];
        put(node, key, Array.from({ length: edit.times ?? 0 }, () => structuredClone(items)).flat());
      } else {
        assert.deepEqual(edit, { wrap: "array" });
        document = [document];
      }
      assert.notDeepEqual(compact(document), before, JSON.stringify(edit));
      continue;
    }
    data ??= compact(document);
    if ("append" in edit) {
      data = Buffer.concat([data, Buffer.from(edit.append, "hex")]);
      continue;
    }
    if ("whole" in edit) {
      data = Buffer.from(edit.whole, "utf8");
      continue;
    }
    const [old, replacement] = "text" in edit
      ? (edit.text ?? []).map((part) => Buffer.from(part, "utf8"))
      : (edit.bytes ?? []).map((part) => Buffer.from(part, "hex"));
    const index = data.indexOf(old!);
    assert.ok(index >= 0, JSON.stringify(edit));
    data = Buffer.concat([data.subarray(0, index), replacement!, data.subarray(index + old!.length)]);
  }
  return data ?? compact(document);
}

function argumentsOf(template: readonly string[], names: Record<string, string>): string[] {
  return template.map((item) => {
    let part = item;
    for (const [name, value] of Object.entries(names)) part = part.replaceAll(`{${name}}`, value);
    return part.startsWith("experiments/") ? join(ROOT, ...part.split("/")) : part;
  });
}

// Each base file, written by this command line or of this repository.
const bases: Record<string, string> = {};
before(async () => {
  for (const [name, base] of Object.entries(VECTORS.bases)) {
    if (base.args === undefined) {
      bases[name] = join(ROOT, ...base.file.split("/"));
      continue;
    }
    const out = join(SCRATCH, "bases", name);
    const { code, error } = await perturb(argumentsOf(base.args, { out }));
    assert.equal(code, base.exit, `${name}: ${error}`);
    bases[name] = join(out, base.file);
  }
});

async function read(
  item: Case,
  folder: string,
): Promise<{ args: string[]; code: number | null; output: string; error: string; written: boolean }[]> {
  mkdirSync(folder, { recursive: true });
  const input = join(folder, "input.json");
  writeFileSync(input, edited(readFileSync(bases[item.base] as string), item.edits));
  const results = [];
  for (const [index, template] of (item.readers ?? (VECTORS.readers[item.base] as string[][])).entries()) {
    const out = join(folder, `out-${index}`);
    const args = argumentsOf(template, { ...bases, input, out });
    results.push({ args, ...(await perturb(args)), written: existsSync(out) });
  }
  return results;
}

for (const item of VECTORS.cases) {
  test(`every reader refuses ${item.name} and writes nothing`, async () => {
    for (const { args, code, output, error, written } of await read(item, join(SCRATCH, "cases", item.name))) {
      const command = args.join(" ");
      assert.equal(code, 2, `${command}: ${error}`);
      const lines = error.split(/\r?\n/).filter(Boolean);
      assert.ok(lines.length === 1 && lines[0]!.startsWith("perturb: "), `${command}: ${error}`);
      if (item.message !== undefined) assert.equal(lines[0], `perturb: ${item.message}`, command);
      assert.equal(output, "", command);
      assert.ok(!written, command);
    }
  });
}

for (const name of Object.keys(VECTORS.readers)) {
  // The negative control: the base, written as the cases write it, is not
  // refused, so a refusal above comes from the case's edit.
  test(`every reader takes the unedited ${name} base`, async () => {
    for (const { args, code, error } of await read({ name, base: name, edits: [] }, join(SCRATCH, "controls", name))) {
      assert.ok(code === 0 || code === 1 || code === 3, `${args.join(" ")}: exit ${code} ${error}`);
    }
  });
}

test("the edits are applied as the vectors state", () => {
  const base = Buffer.from('{"a":[1,2],"b":"x"}');
  const apply = (edits: Edit[]): string => edited(base, edits).toString("utf8");
  assert.equal(apply([{ swap: ["/a/0", "/a/1"] }]), '{"a":[2,1],"b":"x"}');
  assert.equal(apply([{ remove: "/a/0" }, { remove: "/b" }]), '{"a":[2]}');
  assert.equal(apply([{ set: "/c", value: null }]), '{"a":[1,2],"b":"x","c":null}');
  assert.equal(apply([{ repeat: "/a", times: 2 }]), '{"a":[1,2,1,2],"b":"x"}');
  assert.equal(apply([{ wrap: "array" }]), '[{"a":[1,2],"b":"x"}]');
  assert.equal(apply([{ text: ['"x"', '"\u00e9"'] }]), '{"a":[1,2],"b":"\u00e9"}');
  assert.deepEqual(edited(base, [{ bytes: ["7b", "efbbbf7b"] }]), Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), base]));
  assert.deepEqual(edited(base, [{ append: "2078" }]), Buffer.concat([base, Buffer.from(" x")]));
  assert.equal(edited(base, [{ whole: "" }]).length, 0);
  assert.throws(() => apply([{ set: "/b", value: "x" }]));
  assert.throws(() => apply([{ text: ["absent", "x"] }]));
});
