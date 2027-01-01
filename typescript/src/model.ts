/**
 * Portable definitions. Validate both wire inputs and SDK-created plans.
 *
 * The TypeScript engine implements the language-neutral contract in
 * spec/contract.md for perturb.dev/v1 and perturb.dev/v3 definitions
 * (and reads perturb.dev/v1alpha1 records), facts, semantic profiles and
 * failure domains included. It refuses what it cannot verify with a clear
 * error, so every accepted definition and record is exact.
 */

import { createHash } from "node:crypto";
import { openSync, readSync, closeSync } from "node:fs";

export const VERSION = "perturb.dev/v1";
export const LEGACY = "perturb.dev/v1alpha1";
/**
 * The evidence contract of 2.0 (ADR 0092): every injection and commit names
 * its call, and every definition states its sampling.
 */
export const V3 = "perturb.dev/v3";
/**
 * @internal The preview of V3. perturb migrate reads its definitions; nothing
 * else reads them, and nothing reads its records and searches.
 */
export const PREVIEW = "perturb.dev/v3alpha1";
const PREVIEW_DEFINITION =
  `${PREVIEW} was a preview of ${V3}: run perturb migrate on this definition to write it in ${V3}`;
/** @internal What a reader says of a record or a search of the preview. */
export const PREVIEW_EVIDENCE =
  `${PREVIEW} evidence was a preview, and Perturb 1.20 was the last version to read it: ` +
  "run its definition again after perturb migrate";
const UNSAMPLED =
  `A ${V3} definition states its sampling, scripted or independent: add it, or run ` +
  "perturb migrate, which adds scripted";
export const SDK_VERSION = "2.0.0-rc.1";
export const DEADLINE_MS = 300000;
/** The most virtual milliseconds an arm's clock reaches (ADR 0030). */
export const CLOCK_LIMIT = 86_400_000;
export const LEGACY_BUILT_INS: ReadonlySet<string> = new Set([
  "fail",
  "timeout",
  "delay",
  "response_loss",
  "replace",
]);
/**
 * outage (v3 with domains, ADR 0030) takes down a declared domain rather
 * than acting on the calls of one operation. late (v3, ADR 0064) times a
 * write out and completes its request after the agent moved on. redeliver
 * (v3, ADR 0066) delivers a write twice in a row.
 */
export const BUILT_INS: ReadonlySet<string> = new Set([
  ...LEGACY_BUILT_INS,
  "defer",
  "outage",
  "late",
  "redeliver",
]);

export type Capability = "read" | "write" | "call";
/**
 * Where an effect acts on a call. Any number of admit effects run in order
 * before the call is sent; at most one effect acts in each later phase.
 * replace, late and redeliver are the built-in dispatch effects and
 * response_loss the only acknowledge effect.
 */
export type Phase = "admit" | "dispatch" | "response" | "acknowledge";
/** The phases a custom kind can declare (ADR 0023). */
export type CustomPhase = "admit" | "dispatch" | "response";
/**
 * The order of the phases: a search puts a second effect on a call only in a
 * later phase than the first (ADR 0066).
 */
export const PHASES: readonly Phase[] = ["admit", "dispatch", "response", "acknowledge"];

/**
 * The phase an effect of `kind` acts in: replace, late and redeliver at
 * dispatch, response_loss at acknowledge, a custom kind where its host
 * declared, and every other kind at admit (ADR 0023).
 */
export function phaseOfKind(kind: string, declared: ReadonlyMap<string, Phase>): Phase {
  if (kind === "replace" || kind === "late" || kind === "redeliver") return "dispatch";
  if (kind === "response_loss") return "acknowledge";
  return declared.get(kind) ?? "admit";
}
/** The most operations a perturb.dev/v3 record registers (ADR 0052). */
export const MAX_OPERATIONS = 256;
/** The most custom kinds a perturb.dev/v3 record registers (ADR 0052). */
export const MAX_KINDS = 64;
export type Sampling = "scripted" | "independent";
export type Outcome =
  | "Passed"
  | "Failed"
  | "Not Exercised"
  | "Inconclusive"
  | "Aborted"
  | "Infrastructure Error";

/** Invalid input: a definition, record, label or value the contract refuses. */
export class ValidationError extends Error {
  override name = "ValidationError";
}

function refuse(message: string): never {
  throw new ValidationError(message);
}

const LABEL = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/;

export function label(value: unknown): string {
  if (typeof value !== "string" || !LABEL.test(value)) {
    refuse("Expected a short ASCII label starting with a letter, not a payload");
  }
  return value;
}

export function text(value: unknown, maximum: number): string {
  if (
    typeof value !== "string" ||
    value.length < 1 ||
    value.length > maximum ||
    !/^[ -~]*$/.test(value)
  ) {
    refuse(`Expected 1..${maximum} printable ASCII characters`);
  }
  return value;
}

function byKey<V>(a: readonly [string, V], b: readonly [string, V]): number {
  return a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0;
}

/**
 * What the host registered for a perturb.dev/v3 run or search
 * (ADR 0052): the capability of each operation and the phase of each custom
 * kind. A record lists them in ordinal order; they are declarations, which
 * readers hold the design and the evidence to.
 */
export class Registered {
  readonly operations: ReadonlyMap<string, Capability>;
  readonly kinds: ReadonlyMap<string, CustomPhase>;

  constructor(operations: ReadonlyMap<string, Capability>, kinds: ReadonlyMap<string, CustomPhase>) {
    this.operations = new Map([...operations].sort(byKey));
    this.kinds = new Map([...kinds].sort(byKey));
  }

  document(): JsonObject {
    return { operations: Object.fromEntries(this.operations), kinds: Object.fromEntries(this.kinds) };
  }

  /** The same operations with the same capabilities and the same kinds with the same phases. */
  equals(other: Registered): boolean {
    const same = <V>(a: ReadonlyMap<string, V>, b: ReadonlyMap<string, V>): boolean =>
      a.size === b.size && [...a].every(([key, value]) => b.has(key) && b.get(key) === value);
    return same(this.operations, other.operations) && same(this.kinds, other.kinds);
  }
}

/** Stable identifier for a prompt or schema without recording its content. */
export function fingerprint(content: string): string {
  const digest = createHash("sha256").update(content, "utf8").digest("hex");
  return `sha256:${digest.slice(0, 16)}`;
}

const SECRET_WORDS = new Set(
  (
    "key token secret password passwd pwd credential credentials sas signature " +
    "cookie authorization bearer connectionstring"
  ).split(" "),
);
const SECRET_ENDINGS = [
  "apikey",
  "accesskey",
  "accountkey",
  "token",
  "secret",
  "password",
];
const SECRET_VALUE =
  /sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.|AKIA[0-9A-Z]{16}|xox[abprs]-|-----BEGIN|ASIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|hf_[A-Za-z0-9]{30,}|[rs]k_(?:live|test)_[0-9A-Za-z]{10,}|glpat-[0-9A-Za-z_-]{20,}|npm_[A-Za-z0-9]{36}|[A-Za-z0-9+/]{86}==|[A-Za-z][A-Za-z0-9+.-]*:\/\/[^/?#@ :]*:[^/?#@ ]+@/;
const SECRET_PHRASE = /accountkey=|sharedaccesssignature|sig=|password=|pwd=|bearer /i;
// 32 bare hex digits are an Azure or service key under such keys, and a digest
// or an identifier elsewhere.
const HEX_KEYS = ["endpoint", "deployment", "resource", "account", "api", "service"];
const HEX_VALUE = /(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])/;

/**
 * Validate host provenance labels. Values are recorded verbatim, so keys and
 * values that look like credentials are refused; record a fingerprint instead.
 */
export function checkManifest(
  entries: Readonly<Record<string, string>>,
): Record<string, string> {
  const pairs = inOrder(entries);
  if (pairs.length > 32) refuse("Record at most 32 manifest entries");
  for (const [key, value] of pairs) {
    if (label(key).startsWith("perturb.")) {
      refuse("The perturb. manifest prefix is reserved");
    }
    text(value, 128);
    const parts = key.split(/[._-]/).map((part) => part.toLowerCase());
    if (
      parts.some(
        (part) =>
          SECRET_WORDS.has(part) ||
          SECRET_ENDINGS.some((ending) => part.endsWith(ending)),
      ) ||
      SECRET_VALUE.test(value) ||
      SECRET_PHRASE.test(value) ||
      (HEX_KEYS.some((word) => key.toLowerCase().includes(word)) && HEX_VALUE.test(value))
    ) {
      refuse(
        `Manifest entry '${key}' looks like a credential; records keep manifest ` +
          "values verbatim, so leave it out or record fingerprint(value)",
      );
    }
  }
  return { ...entries };
}

/** A JSON number written with a fraction or an exponent, which no integer field accepts. */
export class JsonFloat {
  constructor(readonly lexeme: string) {}
}

export function integer(value: unknown, low: number, high: number): number {
  if (
    typeof value !== "number" ||
    !Number.isInteger(value) ||
    value < low ||
    value > high
  ) {
    refuse(`Expected an integer from ${low} to ${high}`);
  }
  return value === 0 ? 0 : value;
}

export type JsonObject = { [key: string]: unknown };

export function isObject(value: unknown): value is JsonObject {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value) &&
    !(value instanceof JsonFloat) &&
    !(value instanceof Map)
  );
}

export function has(obj: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

/** The value of an own property, never an inherited one. */
export function get(obj: JsonObject, key: string): unknown {
  return has(obj, key) ? obj[key] : undefined;
}

/**
 * The order in which each object's keys were written. JavaScript lists keys
 * that look like array indices first, while Python keeps the written order;
 * code that checks each entry iterates in this order, so that it refuses the
 * entry Python refuses first.
 */
const WRITTEN = new WeakMap<object, readonly string[]>();

/** An object's entries in the order they were written, then any added since. */
export function inOrder<V>(obj: Readonly<Record<string, V>>): [string, V][] {
  const keys = new Set((WRITTEN.get(obj) ?? []).filter((key) => has(obj, key)));
  for (const key of Object.keys(obj)) keys.add(key);
  return [...keys].map((key) => [key, obj[key] as V]);
}

/** @internal An object of pairs that keeps their order, as Python's dict does: a repeated key keeps its first place and its last value. */
export function ordered<V>(pairs: readonly (readonly [string, V])[]): Record<string, V> {
  const obj: Record<string, V> = {};
  for (const [key, value] of pairs) {
    Object.defineProperty(obj, key, { value, enumerable: true, writable: true, configurable: true });
  }
  WRITTEN.set(obj, [...new Set(pairs.map(([key]) => key))]);
  return obj;
}

const MAX_DEPTH = 512;

/**
 * Strict JSON: duplicate properties, a byte-order mark, NaN and trailing data
 * are refused, and a number with a fraction or exponent stays a JsonFloat so
 * that no integer field accepts 1.0 or 1e2, as Python's reader does.
 */
export function decode(source: string): JsonObject {
  let at = 0;
  const fail = (what: string): never =>
    refuse(`Invalid JSON at character ${at}: ${what}`);
  const space = (): void => {
    while (at < source.length) {
      const c = source.charCodeAt(at);
      if (c === 0x20 || c === 0x09 || c === 0x0a || c === 0x0d) at += 1;
      else break;
    }
  };
  const literal = (word: string, value: unknown): unknown => {
    if (source.startsWith(word, at)) {
      at += word.length;
      return value;
    }
    return fail("unexpected token");
  };
  const string = (): string => {
    at += 1;
    let out = "";
    let begun = at;
    while (true) {
      if (at >= source.length) fail("unterminated string");
      const c = source.charCodeAt(at);
      if (c === 0x22) {
        out += source.slice(begun, at);
        at += 1;
        return out;
      }
      if (c < 0x20) fail("control character in string");
      if (c !== 0x5c) {
        at += 1;
        continue;
      }
      out += source.slice(begun, at);
      const e = source[at + 1];
      at += 2;
      switch (e) {
        case '"':
          out += '"';
          break;
        case "\\":
          out += "\\";
          break;
        case "/":
          out += "/";
          break;
        case "b":
          out += "\b";
          break;
        case "f":
          out += "\f";
          break;
        case "n":
          out += "\n";
          break;
        case "r":
          out += "\r";
          break;
        case "t":
          out += "\t";
          break;
        case "u": {
          const hex = source.slice(at, at + 4);
          if (!/^[0-9A-Fa-f]{4}$/.test(hex)) fail("invalid escape");
          out += String.fromCharCode(parseInt(hex, 16));
          at += 4;
          break;
        }
        default:
          fail("invalid escape");
      }
      begun = at;
    }
  };
  const number = (): unknown => {
    const match = /^-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?/.exec(
      source.slice(at),
    );
    if (match === null) return fail("unexpected token");
    at += match[0].length;
    if (match[1] !== undefined || match[2] !== undefined) {
      return new JsonFloat(match[0]);
    }
    // Every integer the contract allows is far smaller. A larger one would round,
    // or become Infinity, which JSON.stringify writes as null.
    const integral = Number(match[0]);
    if (!Number.isSafeInteger(integral)) refuse("JSON integers must lie within ±(2^53 - 1)");
    return integral;
  };
  const value = (depth: number): unknown => {
    if (depth > MAX_DEPTH) refuse("JSON nesting too deep");
    space();
    const c = source[at];
    if (c === "{") {
      at += 1;
      const obj: JsonObject = {};
      const keys: string[] = [];
      WRITTEN.set(obj, keys);
      space();
      if (source[at] === "}") {
        at += 1;
        return obj;
      }
      while (true) {
        space();
        if (source[at] !== '"') fail("expected a property name");
        const key = string();
        space();
        if (source[at] !== ":") fail("expected ':'");
        at += 1;
        const item = value(depth + 1);
        if (has(obj, key)) refuse("Remove duplicate JSON properties");
        keys.push(key);
        Object.defineProperty(obj, key, {
          value: item,
          enumerable: true,
          writable: true,
          configurable: true,
        });
        space();
        if (source[at] === ",") {
          at += 1;
          continue;
        }
        if (source[at] === "}") {
          at += 1;
          return obj;
        }
        fail("expected ',' or '}'");
      }
    }
    if (c === "[") {
      at += 1;
      const items: unknown[] = [];
      space();
      if (source[at] === "]") {
        at += 1;
        return items;
      }
      while (true) {
        items.push(value(depth + 1));
        space();
        if (source[at] === ",") {
          at += 1;
          continue;
        }
        if (source[at] === "]") {
          at += 1;
          return items;
        }
        fail("expected ',' or ']'");
      }
    }
    if (c === '"') return string();
    if (c === "t") return literal("true", true);
    if (c === "f") return literal("false", false);
    if (c === "n") return literal("null", null);
    return number();
  };
  const result = value(0);
  space();
  if (at !== source.length) fail("extra data");
  if (!isObject(result)) refuse("Expected a JSON object");
  return result;
}

/** Decode UTF-8 strictly, keeping a byte-order mark so that decode refuses it. */
export function utf8(data: Uint8Array): string {
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(data);
  } catch {
    return refuse("Expected UTF-8");
  }
}

/**
 * The most a reader reads of a record: all of it for a perturb.dev/v3
 * record or explore.json, V1_RECORD_LIMIT for a v1 or v1alpha1 record (#74).
 * A v3 search stops before a candidate would take its compact
 * explore.json past it (#62).
 */
export const RECORD_LIMIT = 128 * 1024 * 1024;
/** The most a reader takes of a v1 or v1alpha1 record, whose densest form has fewer values per event. */
export const V1_RECORD_LIMIT = 96 * 1024 * 1024;

/** Read at most limit + 1 bytes, refusing a longer file without reading it whole. */
export function boundedRead(path: string, limit: number, what: string): Uint8Array {
  const fd = openSync(path, "r");
  try {
    const chunks: Uint8Array[] = [];
    let size = 0;
    while (size <= limit) {
      const chunk = new Uint8Array(Math.min(1 << 20, limit + 1 - size));
      const n = readSync(fd, chunk, 0, chunk.length, null);
      if (n === 0) break;
      chunks.push(chunk.subarray(0, n));
      size += n;
    }
    if (size > limit) refuse(`${what} too large`);
    const data = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) {
      data.set(chunk, offset);
      offset += chunk.length;
    }
    return data;
  } finally {
    closeSync(fd);
  }
}

export function fields(obj: unknown, required: string, optional = ""): JsonObject {
  const needed = required.split(" ").filter(Boolean);
  const allowed = new Set([...needed, ...optional.split(" ").filter(Boolean)]);
  if (
    !isObject(obj) ||
    !needed.every((key) => has(obj, key)) ||
    Object.keys(obj).some((key) => !allowed.has(key)) ||
    Object.values(obj).some((v) => v === null || v === undefined)
  ) {
    refuse(`Expected non-null fields: ${required}; optional: ${optional || "none"}`);
  }
  return obj;
}

export function items(value: unknown, maximum: number): unknown[] {
  if (!Array.isArray(value) || value.length < 1 || value.length > maximum) {
    refuse(`Expected an array with 1..${maximum} elements`);
  }
  return value;
}

function opt(obj: JsonObject, key: string): string | null {
  return has(obj, key) ? label(obj[key]) : null;
}

export class Fault {
  /**
   * late only (v3, ADR 0064): how many later calls of the arm the
   * request waits for before it completes, unless ms times it instead.
   */
  readonly calls: number | null;

  constructor(
    readonly operation: string,
    readonly kind: string,
    readonly agent: string | null = null,
    readonly after: string | null = null,
    readonly invocation: number | null = null,
    readonly chance = 10000,
    readonly start = 1,
    readonly end = 256,
    readonly limit = 1,
    readonly ms: number | null = null,
    readonly value: string | null = null,
    /** outage only (ADR 0030): the declared domain it takes down; operation is empty. */
    readonly domain: string | null = null,
    /** outage only: the mark that releases it. */
    readonly until: string | null = null,
    calls: number | null = null,
  ) {
    // A late request that ms does not time waits for one later call unless the
    // rule says otherwise, as the canonical form writes it.
    this.calls = kind === "late" && ms === null && calls === null ? 1 : calls;
  }

  static parse(
    item: unknown,
    custom: ReadonlySet<string> = new Set(),
    legacy = false,
  ): Fault {
    if (isObject(item) && get(item, "kind") === "outage") return Fault.outage(item, legacy);
    const obj = fields(
      item,
      "kind operation",
      "agent after invocation chance start end limit ms value calls",
    );
    const kind = label(obj["kind"]);
    if (legacy && !LEGACY_BUILT_INS.has(kind)) {
      refuse(
        `Fault kind '${kind}' needs apiVersion ${VERSION}; ${LEGACY} has built-in kinds only`,
      );
    }
    if (!BUILT_INS.has(kind) && !custom.has(kind)) {
      refuse(
        `Unknown fault kind '${kind}': use delay, timeout, fail, replace, ` +
          "response_loss, defer, outage, late or redeliver, or register a custom kind (custom " +
          "when loading, interventions when running)",
      );
    }
    if (kind === "late") {
      if (has(obj, "value")) refuse("Only replace needs value");
      if (has(obj, "ms") && has(obj, "calls")) {
        refuse(
          "A late request completes after calls later calls or after ms virtual " +
            "milliseconds, not both",
        );
      }
    } else if (has(obj, "calls")) {
      refuse("Only late takes calls");
    } else if ((kind === "delay") !== has(obj, "ms") || (kind === "replace") !== has(obj, "value")) {
      refuse("Only delay needs ms; only replace needs value");
    }
    const start = integer(has(obj, "start") ? obj["start"] : 1, 1, 256);
    const ms = has(obj, "ms")
      ? integer(obj["ms"], 1, kind === "late" ? CLOCK_LIMIT : legacy ? 1000 : 60000)
      : null;
    return new Fault(
      label(obj["operation"]),
      kind,
      opt(obj, "agent"),
      opt(obj, "after"),
      has(obj, "invocation") ? integer(obj["invocation"], 1, 256) : null,
      integer(has(obj, "chance") ? obj["chance"] : 10000, 0, 10000),
      start,
      integer(has(obj, "end") ? obj["end"] : 256, start, 256),
      integer(has(obj, "limit") ? obj["limit"] : 1, 1, 256),
      ms,
      opt(obj, "value"),
      null,
      null,
      kind === "late" && ms === null ? integer(has(obj, "calls") ? obj["calls"] : 1, 1, 256) : null,
    );
  }

  /**
   * An outage of a declared domain (ADR 0030). It begins before the arm's
   * call start once its after mark is recorded and lasts until its until mark,
   * ms virtual milliseconds, limit failed calls or the arm's call end,
   * whichever comes first.
   */
  private static outage(item: JsonObject, legacy: boolean): Fault {
    if (legacy) refuse(`An outage needs apiVersion ${V3}`);
    const obj = fields(item, "kind domain", "after chance start end limit ms until");
    if (integer(has(obj, "chance") ? obj["chance"] : 10000, 0, 10000) !== 10000) {
      refuse("An outage has no chance: it begins when its start and mark are reached");
    }
    const start = integer(has(obj, "start") ? obj["start"] : 1, 1, 256);
    const after = opt(obj, "after");
    const until = opt(obj, "until");
    if (after !== null && after === until) refuse("An outage cannot begin and end at the same mark");
    return new Fault(
      "",
      "outage",
      null,
      after,
      null,
      10000,
      start,
      integer(has(obj, "end") ? obj["end"] : 256, start, 256),
      integer(has(obj, "limit") ? obj["limit"] : 256, 1, 256),
      has(obj, "ms") ? integer(obj["ms"], 1, CLOCK_LIMIT) : null,
      null,
      label(obj["domain"]),
      until,
    );
  }

  document(): JsonObject {
    // An outage has no operation.
    const doc: JsonObject = this.kind === "outage" ? { kind: this.kind } : { operation: this.operation, kind: this.kind };
    if (this.agent !== null) doc["agent"] = this.agent;
    if (this.after !== null) doc["after"] = this.after;
    if (this.invocation !== null) doc["invocation"] = this.invocation;
    doc["chance"] = this.chance;
    doc["start"] = this.start;
    doc["end"] = this.end;
    doc["limit"] = this.limit;
    if (this.ms !== null) doc["ms"] = this.ms;
    if (this.value !== null) doc["value"] = this.value;
    if (this.domain !== null) doc["domain"] = this.domain;
    if (this.until !== null) doc["until"] = this.until;
    if (this.calls !== null) doc["calls"] = this.calls;
    return doc;
  }
}

/**
 * A failure domain of a v3 definition (ADR 0030): operations that an
 * outage takes down together, such as a payment service and its status check.
 */
export class Domain {
  constructor(
    readonly name: string,
    readonly operations: readonly string[],
  ) {}
}

function domains(value: unknown): Domain[] {
  if (!isObject(value) || Object.keys(value).length < 1 || Object.keys(value).length > 8) {
    refuse("Declare 1..8 domains, each a label for 1..16 operations");
  }
  const declared = inOrder(value).map(([name, members]) => {
    const operations = items(members, 16).map(label);
    if (new Set(operations).size !== operations.length) {
      refuse(`Domain '${name}' names an operation twice`);
    }
    return new Domain(label(name), operations);
  });
  // The order of a map's keys means nothing: the canonical definition writes
  // the domains in the ordinal order of their names, so two definitions that
  // differ only in it are one executable design (#56).
  return declared.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
}

/**
 * Whether two rules provably never select the same call. Conservative: it
 * reads the fields, not the draws, so rules that never meet can still fail it.
 */
export function apart(a: Fault, b: Fault, maxCalls: number): boolean {
  if (a.chance === 0 || b.chance === 0) return true;
  if (a.agent !== null && b.agent !== null && a.agent !== b.agent) return true;
  const aFirst = Math.max(a.start, a.invocation ?? 1);
  const aLast = Math.min(a.end, maxCalls);
  const bFirst = Math.max(b.start, b.invocation ?? 1);
  const bLast = Math.min(b.end, maxCalls);
  if (aFirst > aLast || bFirst > bLast || aLast < bFirst || bLast < aFirst) {
    return true;
  }
  return (
    a.invocation !== null &&
    b.invocation !== null &&
    a.invocation !== b.invocation &&
    a.agent === b.agent &&
    a.after === b.after
  );
}

/**
 * What a fact check reads (v3, ADR 0026); every field is absent from other checks. `arm` is the one exception: a
 * `min` or `max` check with `arm: "control"` judges only controls (v3, ADR 0053).
 */
export interface FactCheckFields {
  /** count: the role whose facts it counts. */
  readonly role?: string | null;
  readonly min?: number | null;
  readonly max?: number | null;
  /** count: the slots whose values each get their own group, bounded by max. */
  readonly per?: readonly Slot[] | null;
  /** permits: grant roles add a permit, consume roles use one, revoke roles withdraw them. */
  readonly grant?: readonly string[] | null;
  readonly consume?: readonly string[] | null;
  readonly revoke?: readonly string[] | null;
  /** permits: the slots that keep their own permits. */
  readonly scope?: readonly Slot[] | null;
  /** A seal role: until the arm reports it complete, a decision more facts could change is unknown. */
  readonly closed?: string | null;
  /**
   * min or max: `control` for a goal that every control must satisfy and that a treatment, which may stop safely under
   * its fault, neither breaks nor misses (ADR 0053). Null judges every arm.
   */
  readonly arm?: "control" | null;
  /** calls: only this agent's calls (v3, #77); null counts every agent's. */
  readonly agent?: string | null;
}

export class Check {
  readonly role: string | null;
  readonly min: number | null;
  readonly max: number | null;
  readonly per: readonly Slot[] | null;
  readonly grant: readonly string[] | null;
  readonly consume: readonly string[] | null;
  readonly revoke: readonly string[] | null;
  readonly scope: readonly Slot[] | null;
  readonly closed: string | null;
  readonly arm: "control" | null;
  readonly agent: string | null;

  constructor(
    readonly kind: string,
    readonly metric: string | null = null,
    readonly limit: number | null = null,
    readonly event: string | null = null,
    readonly prior: string | null = null,
    readonly reset: string | null = null,
    readonly then: string | null = null,
    readonly steps: number | null = null,
    readonly name: string | null = null,
    readonly reference: string | null = null,
    /**
     * A committed check (v3): the write whose commits the metric names. A calls check (v3, #77): the
     * operation whose calls it bounds by max. A reconciled check (v3, #78): the write whose commits the facts
     * of role must match.
     */
    readonly operation: string | null = null,
    facts: FactCheckFields = {},
  ) {
    this.role = facts.role ?? null;
    this.min = facts.min ?? null;
    this.max = facts.max ?? null;
    this.per = facts.per ?? null;
    this.grant = facts.grant ?? null;
    this.consume = facts.consume ?? null;
    this.revoke = facts.revoke ?? null;
    this.scope = facts.scope ?? null;
    this.closed = facts.closed ?? null;
    this.arm = facts.arm ?? null;
    this.agent = facts.agent ?? null;
  }

  /** The fact roles a fact check reads, apart from its seal. */
  get roles(): readonly string[] {
    if (this.kind === "count" || this.kind === "reconciled") return [String(this.role)];
    if (this.kind === "permits") {
      return [...(this.grant ?? []), ...(this.consume ?? []), ...(this.revoke ?? [])];
    }
    return [];
  }

  static parse(item: unknown, legacy = false): Check {
    if (!isObject(item)) refuse("Each check must be an object");
    const kind = label(get(item, "kind"));
    if (kind === "committed") {
      const d = fields(item, "kind operation metric");
      return new Check(kind, label(d["metric"]), null, null, null, null, null, null, null, null, label(d["operation"]));
    }
    if (kind === "calls") {
      const d = fields(item, "kind operation max", "agent");
      return new Check(kind, null, null, null, null, null, null, null, null, null, label(d["operation"]), {
        max: integer(d["max"], 0, 256),
        agent: opt(d, "agent"),
      });
    }
    if (kind === "reconciled") {
      const d = fields(item, "kind role operation", "closed");
      const operation = label(d["operation"]);
      return new Check(kind, null, null, null, null, null, null, null, null, null, operation, {
        role: label(d["role"]),
        closed: opt(d, "closed"),
      });
    }
    if (kind === "count") {
      const d = fields(item, "kind role", "min max per closed");
      const low = has(d, "min") ? integer(d["min"], 1, 64) : null;
      const high = has(d, "max") ? integer(d["max"], 0, 64) : null;
      if (low === null && high === null) refuse("A count check states min, max or both");
      if (low !== null && high !== null && low > high) {
        refuse("A count check's min cannot exceed its max");
      }
      const per = has(d, "per") ? slots(d["per"]) : null;
      if (per !== null && (high === null || low !== null)) {
        refuse("A count check bounds each group of per with max alone");
      }
      return new Check(kind, null, null, null, null, null, null, null, null, null, null, {
        role: label(d["role"]),
        min: low,
        max: high,
        per,
        closed: opt(d, "closed"),
      });
    }
    if (kind === "permits") {
      const d = fields(item, "kind grant consume", "revoke scope closed");
      const grant = roles(d["grant"]);
      const consume = roles(d["consume"]);
      const revoke = has(d, "revoke") ? roles(d["revoke"]) : null;
      const named = [...grant, ...consume, ...(revoke ?? [])];
      if (new Set(named).size !== named.length) {
        refuse("A permits check names each role once, as a grant, a use or a withdrawal");
      }
      return new Check(kind, null, null, null, null, null, null, null, null, null, null, {
        grant,
        consume,
        revoke,
        scope: has(d, "scope") ? slots(d["scope"]) : null,
        closed: opt(d, "closed"),
      });
    }
    if (kind === "agrees" || kind === "changed") {
      if (legacy) refuse(`Metric relations need apiVersion ${VERSION}`);
      const d = fields(item, "kind metric reference");
      const metric = label(d["metric"]);
      const reference = label(d["reference"]);
      if (metric === reference) refuse("A metric cannot be its own reference");
      return new Check(kind, metric, null, null, null, null, null, null, null, reference);
    }
    if (kind === "max" || kind === "min") {
      const d = fields(item, "kind metric limit", "arm");
      if (has(d, "arm") && d["arm"] !== "control") {
        refuse("A check judges every arm, or with arm control only the controls");
      }
      return new Check(kind, label(d["metric"]), integer(d["limit"], 0, 1000000), null, null, null, null, null, null,
        null, null, { arm: has(d, "arm") ? "control" : null });
    }
    if (kind === "require") {
      return new Check(kind, null, null, label(fields(item, "kind event")["event"]));
    }
    if (kind === "before") {
      const d = fields(item, "kind event prior", "reset");
      return new Check(kind, null, null, label(d["event"]), label(d["prior"]), opt(d, "reset"));
    }
    if (kind === "within") {
      const d = fields(item, "kind event then steps");
      return new Check(
        kind,
        null,
        null,
        label(d["event"]),
        null,
        null,
        label(d["then"]),
        integer(d["steps"], 1, 256),
      );
    }
    if (kind === "evaluator") {
      if (legacy) refuse(`Evaluator checks need apiVersion ${VERSION}`);
      return new Check(kind, null, null, null, null, null, null, null, label(fields(item, "kind name")["name"]));
    }
    if (kind === "attested") {
      if (legacy) refuse(`Attested checks need apiVersion ${V3}`);
      return new Check(kind, null, null, null, null, null, null, null, label(fields(item, "kind name")["name"]));
    }
    return refuse(
      "Expected max, min, require, before, within" +
        (legacy
          ? ""
          : ", agrees, changed, evaluator, committed, calls, count, permits, reconciled or attested"),
    );
  }

  document(): JsonObject {
    const doc: JsonObject = { kind: this.kind };
    const entries: [string, unknown][] = [
      ["metric", this.metric],
      ["limit", this.limit],
      ["event", this.event],
      ["prior", this.prior],
      ["reset", this.reset],
      ["then", this.then],
      ["steps", this.steps],
      ["name", this.name],
      ["reference", this.reference],
      ["operation", this.operation],
      ["role", this.role],
      ["min", this.min],
      ["max", this.max],
      ["per", this.per],
      ["grant", this.grant],
      ["consume", this.consume],
      ["revoke", this.revoke],
      ["scope", this.scope],
      ["closed", this.closed],
      ["arm", this.arm],
      ["agent", this.agent],
    ];
    for (const [key, value] of entries) {
      if (value !== null) doc[key] = Array.isArray(value) ? [...value] : value;
    }
    return doc;
  }
}

/** The integer slots of a fact, in record order. */
export const SLOTS = ["subject", "value", "revision", "actor", "unit", "source"] as const;
export type Slot = (typeof SLOTS)[number];

function slots(value: unknown): Slot[] {
  const names = items(value, SLOTS.length).map(label);
  if (
    new Set(names).size !== names.length ||
    names.some((n) => !(SLOTS as readonly string[]).includes(n))
  ) {
    refuse(`Name distinct fact slots from ${SLOTS.join(", ")}`);
  }
  return names as Slot[];
}

function roles(value: unknown): string[] {
  return items(value, 8).map(label);
}

/**
 * A fact role a v3 definition allows (ADR 0026). A slot without a range
 * is 0. A seal has no slots: the system of record reports it, complete or not,
 * when the history of the roles it closes ends.
 */
export class Declaration {
  constructor(
    readonly role: string,
    readonly seal = false,
    readonly subject: readonly [number, number] | null = null,
    readonly value: readonly [number, number] | null = null,
    readonly revision: readonly [number, number] | null = null,
    readonly actor: readonly [number, number] | null = null,
    readonly unit: readonly [number, number] | null = null,
    readonly source: readonly [number, number] | null = null,
  ) {}

  static parse(item: unknown): Declaration {
    const obj = fields(item, "role", `seal ${SLOTS.join(" ")}`);
    if (has(obj, "seal")) {
      if (obj["seal"] !== true || SLOTS.some((s) => has(obj, s))) {
        refuse('A seal is {"role": ..., "seal": true}, without slots');
      }
      return new Declaration(label(obj["role"]), true);
    }
    const ranges = new Map<Slot, readonly [number, number]>();
    for (const slot of SLOTS) {
      if (!has(obj, slot)) continue;
      const bounds = obj[slot];
      if (!Array.isArray(bounds) || bounds.length !== 2) refuse(`Declare ${slot} as [low, high]`);
      const top = slot === "value" ? 1000000 : 255;
      const low = integer(bounds[0], 0, top);
      ranges.set(slot, [low, integer(bounds[1], low, top)]);
    }
    const range = (slot: Slot): readonly [number, number] | null => ranges.get(slot) ?? null;
    return new Declaration(
      label(obj["role"]),
      false,
      range("subject"),
      range("value"),
      range("revision"),
      range("actor"),
      range("unit"),
      range("source"),
    );
  }

  document(): JsonObject {
    const doc: JsonObject = { role: this.role };
    if (this.seal) doc["seal"] = true;
    for (const slot of SLOTS) {
      const bounds = this[slot];
      if (bounds !== null) doc[slot] = [...bounds];
    }
    return doc;
  }
}

/**
 * Each role is declared once, and a fact check reads declared roles and is
 * closed by a declared seal.
 */
function bindFacts(facts: readonly Declaration[], checks: readonly Check[]): void {
  const declared = facts.map((d) => d.role);
  if (new Set(declared).size !== declared.length) refuse("Declare each fact role once");
  const seals = new Set(facts.filter((d) => d.seal).map((d) => d.role));
  checks.forEach((c, index) => {
    const n = index + 1;
    for (const role of c.roles) {
      if (!declared.includes(role) || seals.has(role)) {
        refuse(`Check ${n} reads facts of '${role}'; declare it in facts, not as a seal`);
      }
    }
    if (c.closed !== null && !seals.has(c.closed)) {
      refuse(`Check ${n} is closed by '${c.closed}'; declare it in facts with "seal": true`);
    }
  });
}

/**
 * The declared sampling, tolerance and confidence (ADR 0027), which V3 requires
 * and earlier contracts refuse.
 */
function sampling(
  obj: JsonObject,
): [Sampling | null, number | null, number | null] {
  const declared = ["sampling", "tolerance", "confidence"].some((key) => has(obj, key));
  if (obj["apiVersion"] !== V3) {
    if (declared) {
      refuse(
        `Sampling and tolerance need apiVersion ${V3}: earlier records state no assurance`,
      );
    }
    return [null, null, null];
  }
  const kind = get(obj, "sampling");
  if (kind === undefined) refuse(UNSAMPLED);
  if (kind !== "scripted" && kind !== "independent") refuse("Use sampling scripted or independent");
  if (has(obj, "tolerance") && kind !== "independent") {
    refuse(
      "A tolerance needs independent sampling: scripted trials repeat one path " +
        "and rule out no failure rate",
    );
  }
  if (has(obj, "confidence") && !has(obj, "tolerance")) {
    refuse("A confidence needs a tolerance");
  }
  if (!has(obj, "tolerance")) return [kind, null, null];
  return [
    "independent",
    integer(obj["tolerance"], 10, 9999),
    integer(has(obj, "confidence") ? obj["confidence"] : 9500, 5000, 9999),
  ];
}

/**
 * A semantic profile and one of its cases (v3, ADR 0028). The SDK's
 * evaluator for the profile decides the definition's attested checks over the
 * facts its host reports.
 */
export class ProfileCase {
  readonly case: string;

  constructor(
    readonly name: string,
    value: string,
  ) {
    this.case = value;
  }
}

/**
 * @internal What a profile fixes in a definition, and its SDK evaluator.
 * Facts, decisions and events are typed in the layers above the model.
 */
export interface Profile {
  readonly cases: readonly string[];
  readonly operations: ReadonlyMap<string, Capability>;
  checks(value: string): readonly string[];
  fault(value: string): Fault;
  validate(fact: unknown): void;
  decide(
    value: string,
    facts: readonly unknown[],
    control: readonly unknown[] | null,
    events: readonly unknown[],
  ): readonly unknown[];
}

// Registered by the semantic modules when the package loads. Their
// simulations need the engine, which the model cannot import.
const PROFILES = new Map<string, Profile>();

/** @internal Register a profile once; a host can neither add nor replace one. */
export function registerProfile(name: string, profile: Profile): void {
  if (PROFILES.has(name)) refuse(`Profile ${name} is already registered`);
  PROFILES.set(name, profile);
}

/** @internal The registered profile of a parsed definition. */
export function profileOf(name: string): Profile {
  const found = PROFILES.get(name);
  if (found === undefined) refuse(`Unknown semantic profile ${name}`);
  return found;
}

function sameFault(a: Fault, b: Fault): boolean {
  return (
    a.operation === b.operation &&
    a.kind === b.kind &&
    a.agent === b.agent &&
    a.after === b.after &&
    a.invocation === b.invocation &&
    a.chance === b.chance &&
    a.start === b.start &&
    a.end === b.end &&
    a.limit === b.limit &&
    a.ms === b.ms &&
    a.value === b.value &&
    a.domain === b.domain &&
    a.until === b.until
  );
}

/**
 * The profile a definition names, and what it fixes: the target, the one
 * fault that delivers the case and the profile's attested checks, in order.
 */
function profileCase(
  obj: JsonObject,
  target: unknown,
  faults: readonly Fault[],
  checks: readonly Check[],
  facts: readonly Declaration[],
  kind: Sampling | null,
): ProfileCase | null {
  const attested = checks.filter((c) => c.kind === "attested").length;
  if (!has(obj, "profile")) {
    if (attested > 0) {
      refuse("An attested check needs a profile: the profile's SDK evaluator decides it");
    }
    return null;
  }
  if (obj["apiVersion"] !== V3) {
    refuse(`A profile needs apiVersion ${V3}: earlier records keep no facts`);
  }
  const d = fields(obj["profile"], "name case");
  const name = label(d["name"]);
  const value = label(d["case"]);
  const spec = PROFILES.get(name);
  if (spec === undefined) {
    refuse(`Use one of the profiles ${[...PROFILES.keys()].sort().join(", ")}, not '${name}'`);
  }
  if (!spec.cases.includes(value)) refuse(`Profile ${name} has no case '${value}'`);
  if (facts.length > 0) {
    refuse(`Profile ${name} declares its own facts; remove the definition's facts`);
  }
  if (target !== name) refuse(`A definition of profile ${name} targets '${name}'`);
  const names = spec.checks(value);
  if (
    attested !== checks.length ||
    checks.length !== names.length ||
    checks.some((c, n) => c.name !== names[n])
  ) {
    refuse(
      `Profile ${name} decides the attested checks ${names.join(", ")}, in that order, and no others`,
    );
  }
  const fault = spec.fault(value);
  if (faults.length !== 1 || !sameFault(faults[0] as Fault, fault)) {
    refuse(
      `Profile ${name} delivers case '${value}' with one fault: ${fault.kind} ` +
        `on '${fault.operation}' at invocation 1` +
        (fault.value !== null ? ` with value '${fault.value}'` : ""),
    );
  }
  if (kind === "independent") {
    refuse(`Profile ${name} replays one scripted case; it cannot sample independent trials`);
  }
  return new ProfileCase(name, value);
}

/** An empty array is a text answer. A provider failure carries no response payload. */
export type RecordedTurn =
  | readonly string[]
  | { readonly unordered: readonly string[] }
  | { readonly error: "provider" };

export interface RecordedScript {
  readonly operation: string;
  readonly control: readonly RecordedTurn[];
  readonly treatment: readonly RecordedTurn[];
}

function recordedTurns(raw: unknown): RecordedTurn[] {
  if (!Array.isArray(raw) || raw.length > 256) refuse("Each arm has at most 256 recorded turns");
  return Array.from(raw, (turn): RecordedTurn => {
    if (Array.isArray(turn)) {
      if (turn.length > 16) refuse("A recorded turn has at most 16 tools");
      return Array.from(turn, label);
    }
    if (isObject(turn) && has(turn, "error")) {
      if (fields(turn, "error")["error"] !== "provider") refuse("A recorded error must be provider");
      return { error: "provider" };
    }
    const group = fields(turn, "unordered");
    const unordered = Array.from(items(group["unordered"], 16), label);
    if (unordered.some((name, i) => i > 0 && name < unordered[i - 1]!)) {
      refuse("List unordered tools in ordinal order");
    }
    return { unordered };
  });
}

function recordedScript(value: unknown): RecordedScript {
  const obj = fields(value, "operation control treatment");
  return {
    operation: label(obj["operation"]),
    control: recordedTurns(obj["control"]),
    treatment: recordedTurns(obj["treatment"]),
  };
}

export interface ValidateOptions {
  /** The registered custom fault kinds. */
  readonly custom?: ReadonlySet<string>;
  /** The registered evaluator names. */
  readonly evaluators?: ReadonlySet<string>;
  /** The phase each custom kind acts in; admit when absent. */
  readonly phases?: ReadonlyMap<string, Phase>;
}

export class Experiment {
  constructor(
    readonly name: string,
    readonly target: string,
    readonly hypothesis: string,
    readonly faults: readonly Fault[],
    readonly checks: readonly Check[],
    readonly trials = 1,
    readonly seed = 0,
    readonly maxCalls = 64,
    readonly deadlineMs = DEADLINE_MS,
    /** The evidence contract that runs record: VERSION (also for a legacy definition) or V3. */
    readonly apiVersion: string = VERSION,
    /** Whether trials replay one script or sample the system (ADR 0027): V3 requires it, and VERSION has none. */
    readonly sampling: Sampling | null = null,
    readonly tolerance: number | null = null,
    readonly confidence: number | null = null,
    /** The fact roles its host reports (v3, ADR 0026). */
    readonly facts: readonly Declaration[] = [],
    /**
     * The failure domains its outages take down (v3, ADR 0030). A
     * definition that declares domains runs on a virtual clock and its records
     * keep the time of every event.
     */
    readonly domains: readonly Domain[] = [],
    /**
     * The semantic profile whose SDK evaluator decides the attested checks, and
     * the case its one fault delivers (v3, ADR 0028).
     */
    readonly profile: ProfileCase | null = null,
    readonly script: RecordedScript | null = null,
  ) {}

  /** Whether runs keep a virtual clock in their records (ADR 0030). */
  get timed(): boolean {
    return this.domains.length > 0;
  }

  /** Load a definition file of at most 64 KiB. */
  static load(path: string, options: { custom?: ReadonlySet<string> } = {}): Experiment {
    const data = boundedRead(path, 65536, "Experiment");
    return Experiment.parse(decode(utf8(data)), options);
  }

  static parse(value: unknown, options: { custom?: ReadonlySet<string> } = {}): Experiment {
    const custom = options.custom ?? new Set<string>();
    const stated = isObject(value) ? get(value, "apiVersion") : undefined;
    if (stated === PREVIEW) refuse(PREVIEW_DEFINITION);
    const legacy = stated === LEGACY;
    const obj = fields(
      value,
      "apiVersion name target hypothesis trials seed faults checks",
      legacy
        ? "max_calls"
        : "max_calls deadline_ms facts profile sampling tolerance confidence domains script",
    );
    const version = obj["apiVersion"];
    if (version !== VERSION && version !== LEGACY && version !== V3) {
      refuse(`Use apiVersion ${V3} or ${VERSION}`);
    }
    if (version !== V3 && has(obj, "script")) refuse(`A recorded script needs apiVersion ${V3}`);
    const script = has(obj, "script") ? recordedScript(obj["script"]) : null;
    const hypothesis = obj["hypothesis"];
    if (
      typeof hypothesis !== "string" ||
      hypothesis.trim() === "" ||
      !/^[ -~]{1,256}$/.test(hypothesis)
    ) {
      refuse("State the hypothesis in 1..256 printable ASCII characters");
    }
    const faults = items(obj["faults"], 16).map((f) => Fault.parse(f, custom, legacy));
    const checks = items(obj["checks"], 32).map((c) => Check.parse(c, legacy));
    if (version !== V3 && checks.some((c) => c.arm !== null)) {
      refuse(
        `A check that judges only controls needs apiVersion ${V3}: earlier readers judge every check in every arm`,
      );
    }
    if (version !== V3 && checks.some((c) => c.kind === "committed")) {
      refuse(
        `A committed check needs apiVersion ${V3}: earlier records do not name ` +
          "the call that committed",
      );
    }
    if (version !== V3 && checks.some((c) => c.kind === "calls")) {
      refuse(
        `A calls check needs apiVersion ${V3}: earlier readers do not know an arm ` +
          "that the call cap stopped after it broke one",
      );
    }
    const factChecks = ["count", "permits", "reconciled"];
    if (version !== V3 && (has(obj, "facts") || checks.some((c) => factChecks.includes(c.kind)))) {
      refuse(`Facts and fact checks need apiVersion ${V3}: earlier records keep no facts`);
    }
    if (version !== V3 && faults.some((f) => f.kind === "late")) {
      refuse(
        `A late fault needs apiVersion ${V3}: earlier records cannot show a request ` +
          "that completes after its call ended",
      );
    }
    if (version !== V3 && faults.some((f) => f.kind === "redeliver")) {
      refuse(
        `A redeliver fault needs apiVersion ${V3}: earlier records cannot ` +
          "show two commits of one call",
      );
    }
    const facts = has(obj, "facts") ? items(obj["facts"], 32).map((d) => Declaration.parse(d)) : [];
    bindFacts(facts, checks);
    const [kind, tolerance, confidence] = sampling(obj);
    const profile = profileCase(obj, obj["target"], faults, checks, facts, kind);
    const deadlineMs = integer(
      has(obj, "deadline_ms") ? obj["deadline_ms"] : DEADLINE_MS,
      100,
      3600000,
    );
    faults.forEach((f, n) => {
      if (f.kind !== "outage" && f.kind !== "late" && f.ms !== null && f.ms >= deadlineMs) {
        refuse(`Fault ${n + 1}: the delay must be shorter than deadline_ms`);
      }
    });
    if (version !== V3 && (has(obj, "domains") || faults.some((f) => f.kind === "outage"))) {
      refuse(`Domains and outages need apiVersion ${V3}: earlier records keep no virtual time`);
    }
    const declared = has(obj, "domains") ? domains(obj["domains"]) : [];
    const names = new Set(declared.map((d) => d.name));
    faults.forEach((f, n) => {
      if (f.kind === "outage" && !names.has(f.domain as string)) {
        refuse(`Fault ${n + 1} takes down '${f.domain}'; declare it in domains`);
      }
    });
    faults.forEach((f, n) => {
      if (f.kind === "late" && f.ms !== null && declared.length === 0) {
        refuse(
          `Fault ${n + 1}: a late request timed by ms needs domains, which keep the ` +
            "arm's virtual clock",
        );
      }
    });
    // Before any host binds operations: replace needs a read, and
    // response_loss, late, redeliver and a committed or reconciled check a
    // write.
    const replaced = new Set(faults.filter((f) => f.kind === "replace").map((f) => f.operation));
    const conflict = [
      ...faults
        .filter((f) => f.kind === "response_loss" || f.kind === "late" || f.kind === "redeliver")
        .map((f) => f.operation),
      ...checks
        .filter((c) => c.kind === "committed" || c.kind === "reconciled")
        .map((c) => c.operation as string),
    ]
      .filter((operation) => replaced.has(operation))
      .sort()[0];
    if (conflict !== undefined) {
      refuse(
        `Operation '${conflict}' cannot be both a read (replace) and a write (response_loss, late, redeliver, committed or reconciled)`,
      );
    }
    return new Experiment(
      label(obj["name"]),
      label(obj["target"]),
      hypothesis,
      faults,
      checks,
      integer(obj["trials"], 1, 100),
      integer(obj["seed"], 0, 1000000),
      integer(has(obj, "max_calls") ? obj["max_calls"] : 64, 1, 256),
      deadlineMs,
      version === V3 ? V3 : VERSION,
      kind,
      tolerance,
      confidence,
      facts,
      declared,
      profile,
      script,
    );
  }

  /** The same definition with another hypothesis, as a record redacts it. */
  withHypothesis(hypothesis: string): Experiment {
    return this.copy({ hypothesis });
  }

  /** @internal The same definition with another seed, as run --seed gives it. */
  withSeed(seed: number): Experiment {
    return this.copy({ seed });
  }

  /** @internal The same definition with another name, faults or trials, as a search derives them. */
  derive(changes: { readonly name?: string; readonly faults?: readonly Fault[]; readonly trials?: number }): Experiment {
    return this.copy(changes);
  }

  private copy(changes: {
    readonly name?: string;
    readonly hypothesis?: string;
    readonly faults?: readonly Fault[];
    readonly trials?: number;
    readonly seed?: number;
  }): Experiment {
    return new Experiment(
      changes.name ?? this.name,
      this.target,
      changes.hypothesis ?? this.hypothesis,
      changes.faults ?? this.faults,
      this.checks,
      changes.trials ?? this.trials,
      changes.seed ?? this.seed,
      this.maxCalls,
      this.deadlineMs,
      this.apiVersion,
      this.sampling,
      this.tolerance,
      this.confidence,
      this.facts,
      this.domains,
      this.profile,
      this.script,
    );
  }

  /**
   * Expanded form, in the definition's own contract unless version names
   * another. It refuses a design the legacy form cannot express, and any change
   * into or out of v3, whose runs record different evidence.
   */
  definition(version: string = this.apiVersion): JsonObject {
    if (version !== VERSION && version !== LEGACY && version !== V3) {
      refuse(`Unsupported apiVersion '${version}'`);
    }
    if ((version === V3) !== (this.apiVersion === V3)) {
      refuse(`A ${this.apiVersion} definition cannot be written as ${version}`);
    }
    if (
      version === LEGACY &&
      (this.deadlineMs !== DEADLINE_MS ||
        this.faults.some((f) => !LEGACY_BUILT_INS.has(f.kind) || (f.ms ?? 0) > 1000) ||
        this.checks.some((c) => ["evaluator", "agrees", "changed"].includes(c.kind)))
    ) {
      refuse(
        `${LEGACY} cannot express deadline_ms, custom fault kinds, defer, delays ` +
          "over 1000 ms, metric relations or evaluator checks",
      );
    }
    const doc: JsonObject = {
      name: this.name,
      target: this.target,
      hypothesis: this.hypothesis,
      faults: this.faults.map((f) => f.document()),
      checks: this.checks.map((c) => c.document()),
      // The declarations follow the checks that read them.
      ...(this.facts.length > 0 ? { facts: this.facts.map((d) => d.document()) } : {}),
      trials: this.trials,
      seed: this.seed,
      max_calls: this.maxCalls,
    };
    if (version !== LEGACY) doc["deadline_ms"] = this.deadlineMs;
    doc["apiVersion"] = version;
    if (this.profile !== null) doc["profile"] = { name: this.profile.name, case: this.profile.case };
    if (this.sampling !== null) doc["sampling"] = this.sampling;
    if (this.tolerance !== null) doc["tolerance"] = this.tolerance;
    if (this.confidence !== null) doc["confidence"] = this.confidence;
    if (this.domains.length > 0) {
      doc["domains"] = Object.fromEntries(this.domains.map((d) => [d.name, [...d.operations]]));
    }
    if (this.script !== null) doc["script"] = recordedScript(this.script);
    return doc;
  }

  /**
   * Bind the definition to a target, its operations and the host's
   * registrations. A v3 definition whose rules could put two effects in
   * one later phase of one call is refused.
   */
  validate(
    target: string,
    operations: ReadonlyMap<string, Capability>,
    options: ValidateOptions = {},
  ): void {
    const custom = options.custom ?? new Set<string>();
    const evaluators = options.evaluators ?? new Set<string>();
    const declared = options.phases ?? new Map<string, Phase>();
    for (const kind of custom) {
      if (BUILT_INS.has(kind)) {
        refuse("Custom interventions cannot override built-in effects");
      }
    }
    for (const kind of [...custom].sort()) label(kind);
    for (const [kind, phase] of declared) {
      if (!custom.has(kind)) refuse(`'${kind}' has a phase but is not a custom kind`);
      if (phase !== "admit" && phase !== "dispatch" && phase !== "response") {
        refuse(`'${kind}' must act in admit, dispatch or response, not '${phase}'`);
      }
    }
    Experiment.parse(this.definition(), { custom });
    if (target !== this.target) {
      refuse(
        `The definition targets '${this.target}', not '${target}'; select the matching scenario`,
      );
    }
    for (const [name, capability] of operations) {
      label(name);
      if (capability !== "read" && capability !== "write" && capability !== "call") {
        refuse(`Declare '${name}' as read, write or call`);
      }
    }
    if (this.apiVersion === V3 && (operations.size > MAX_OPERATIONS || custom.size > MAX_KINDS)) {
      refuse(
        `Register at most ${MAX_OPERATIONS} operations and ${MAX_KINDS} custom kinds, the most a record lists`,
      );
    }
    if (this.profile !== null) {
      const fixed = profileOf(this.profile.name).operations;
      if (operations.size !== fixed.size || [...fixed].some(([name, cap]) => operations.get(name) !== cap)) {
        refuse(
          `Profile ${this.profile.name} reads its facts from the operations ` +
            [...fixed].map(([name, cap]) => `${name} (${cap})`).join(", ") +
            "; register exactly those",
        );
      }
    }
    for (const d of this.domains) {
      for (const member of d.operations) {
        if (!operations.has(member)) {
          refuse(`Domain '${d.name}' names '${member}'; register that operation before running`);
        }
      }
    }
    if (this.script !== null) {
      const tools = [...this.script.control, ...this.script.treatment].flatMap((turn) =>
        "error" in turn ? [] : "unordered" in turn ? turn.unordered : turn,
      );
      for (const name of [this.script.operation, ...tools]) {
        if (!operations.has(name)) refuse(`Script names '${name}'; register that operation before running`);
      }
    }
    this.faults.forEach((f, index) => {
      const n = index + 1;
      if (f.kind === "outage") return;
      const cap = operations.get(f.operation);
      if (cap === undefined) {
        refuse(`Fault ${n} targets '${f.operation}'; register that operation before running`);
      }
      if (f.kind === "response_loss" && cap !== "write") {
        refuse(`Fault ${n}: response_loss requires a write with a commit receipt`);
      }
      if (f.kind === "late" && cap !== "write") {
        refuse(`Fault ${n}: late requires a write with a commit receipt`);
      }
      if (f.kind === "redeliver" && cap !== "write") {
        refuse(`Fault ${n}: redeliver requires a write with a commit receipt`);
      }
      if (f.kind === "replace" && cap !== "read") {
        refuse(`Fault ${n}: replace requires a read boundary returning a label`);
      }
      if (f.kind !== "late" && f.ms !== null && f.ms >= this.deadlineMs) {
        refuse(`Fault ${n}: the delay must be shorter than deadline_ms`);
      }
    });
    const named = new Set(
      this.checks.filter((c) => c.kind === "evaluator").map((c) => c.name),
    );
    this.checks.forEach((c, index) => {
      const n = index + 1;
      if (c.kind === "evaluator" && !evaluators.has(String(c.name))) {
        refuse(
          `Check ${n} uses evaluator '${c.name}'; register it with the SDK ` +
            "(the CLIs cannot run evaluators)",
        );
      }
      if ((c.kind === "committed" || c.kind === "reconciled") && operations.get(String(c.operation)) !== "write") {
        refuse(
          `Check ${n}: ${c.kind} names '${c.operation}', which must be a registered write`,
        );
      }
      if (c.kind === "calls" && !operations.has(String(c.operation))) {
        refuse(`Check ${n}: calls names '${c.operation}'; register that operation before running`);
      }
    });
    const unused = [...evaluators].filter((e) => !named.has(e)).sort()[0];
    if (unused !== undefined) {
      refuse(
        `Evaluator '${unused}' is registered but no check uses it; add ` +
          `{"kind": "evaluator", "name": "${unused}"} to the checks`,
      );
    }
    if (this.apiVersion === V3) this.refusePhases(declared);
  }

  /**
   * Refuse two rules that can act in one later phase of one call. Only a custom
   * kind and redeliver continue past their phase; replace, late and
   * response_loss end the call, so a later rule never acts after them.
   */
  private refusePhases(declared: ReadonlyMap<string, Phase>): void {
    const phase = (kind: string): Phase => phaseOfKind(kind, declared);
    this.faults.forEach((a, i) => {
      const shared = phase(a.kind);
      if (shared === "admit" || (BUILT_INS.has(a.kind) && a.kind !== "redeliver")) return;
      for (let j = i + 1; j < this.faults.length; j += 1) {
        const b = this.faults[j] as Fault;
        if (
          b.operation === a.operation &&
          phase(b.kind) === shared &&
          !apart(a, b, this.maxCalls)
        ) {
          refuse(
            `Faults ${i + 1} (${a.kind}) and ${j + 1} (${b.kind}) can act in the ` +
              `${shared} phase of one call of '${a.operation}', where only one effect ` +
              "can; aim them at different invocations, agents or call windows",
          );
        }
      }
    });
  }
}

/** A number that Python holds as a float, so it is written with a fraction. */
export class Float {
  constructor(readonly value: number) {}
}

/** The shortest digits that read back as x, in Python's repr layout. */
export function pythonFloat(x: number): string {
  if (!Number.isFinite(x)) throw new ValidationError("A report holds finite numbers only");
  if (Object.is(x, -0)) return "-0.0";
  const [mantissa, power] = x.toExponential().split("e") as [string, string];
  const sign = mantissa.startsWith("-") ? "-" : "";
  const digits = mantissa.replace("-", "").replace(".", "");
  const exponent = Number(power);
  if (exponent < -4 || exponent >= 16) {
    const fraction = digits.length > 1 ? `.${digits.slice(1)}` : "";
    const scale = `${exponent < 0 ? "-" : "+"}${String(Math.abs(exponent)).padStart(2, "0")}`;
    return `${sign}${digits[0]}${fraction}e${scale}`;
  }
  if (exponent < 0) return `${sign}0.${"0".repeat(-exponent - 1)}${digits}`;
  const whole = digits.slice(0, exponent + 1).padEnd(exponent + 1, "0");
  return `${sign}${whole}.${digits.slice(exponent + 1) || "0"}`;
}

/** A JSON string as Python's json.dumps writes it, with only ASCII characters. */
function pythonString(value: string): string {
  let out = '"';
  for (const ch of value) {
    const code = ch.codePointAt(0) as number;
    if (ch === '"') out += '\\"';
    else if (ch === "\\") out += "\\\\";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (ch === "\b") out += "\\b";
    else if (ch === "\f") out += "\\f";
    else if (code >= 0x20 && code <= 0x7e) out += ch;
    else {
      for (let i = 0; i < ch.length; i += 1) {
        out += `\\u${ch.charCodeAt(i).toString(16).padStart(4, "0")}`;
      }
    }
  }
  return `${out}"`;
}

export type Layout = "compact" | "spaced" | "indented";

/**
 * value as Python's json.dumps writes it: compact with separators (",", ":"),
 * spaced by default, or indented by two spaces.
 */
export function pythonJson(value: unknown, layout: Layout = "spaced", depth = 0): string {
  if (value === null || value === undefined) return "null";
  if (value === true) return "true";
  if (value === false) return "false";
  if (value instanceof Float) return pythonFloat(value.value);
  if (value instanceof JsonFloat) {
    // A decoded float, as Python writes the float it read: json.loads reads 1e400 as inf.
    const x = Number(value.lexeme);
    return Number.isFinite(x) ? pythonFloat(x) : x > 0 ? "Infinity" : "-Infinity";
  }
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new ValidationError("Expected an integer");
    return String(value);
  }
  if (typeof value === "string") return pythonString(value);
  const [comma, colon] = layout === "compact" ? [",", ":"] : layout === "spaced" ? [", ", ": "] : [",", ": "];
  const entries = Array.isArray(value)
    ? value.map((item): [string | null, unknown] => [null, item])
    : value instanceof Map
      ? [...value].map(([k, v]): [string | null, unknown] => [String(k), v])
      : Object.entries(value as object).map(([k, v]): [string | null, unknown] => [k, v]);
  const [open, close] = Array.isArray(value) ? ["[", "]"] : ["{", "}"];
  if (entries.length === 0) return `${open}${close}`;
  const parts = entries.map(
    ([key, item]) =>
      (key === null ? "" : `${pythonString(key)}${colon}`) + pythonJson(item, layout, depth + 1),
  );
  if (layout !== "indented") return `${open}${parts.join(comma)}${close}`;
  const inner = "  ".repeat(depth + 1);
  return `${open}\n${inner}${parts.join(`${comma}\n${inner}`)}\n${"  ".repeat(depth)}${close}`;
}

/**
 * The members of each object of a perturb.dev/v3 document, in the order
 * the canonical form writes them (ADR 0080), each with the shape of its value
 * or of its array's items. "map" is an object whose keys are data. apiVersion
 * and the provenance manifest are not listed: they open and close a document.
 */
const SHAPES: ReadonlyMap<string, ReadonlyMap<string, string>> = new Map(
  Object.entries({
    definition:
      "name target hypothesis faults:rule checks:check facts:declaration trials seed max_calls deadline_ms " +
      "profile:profile sampling tolerance confidence domains:map script:script",
    script: "operation control treatment",
    rule: "operation kind agent after invocation chance start end limit ms value domain until calls",
    check:
      "kind metric limit event prior reset then steps name reference operation role min max per grant consume " +
      "revoke scope closed arm agent",
    declaration: "role seal subject value revision actor unit source",
    profile: "name case",
    run: "name target variant results:row design:definition registered:registered verdict assurance:assurance",
    row: "trial arm outcome issues metrics:map events:event facts:fact decisions:decision",
    event: "seq kind name agent rule call stop exposure gather time",
    fact: "role subject value revision actor unit source complete anchor call",
    decision: "passed reason fact reference",
    registered: "operations:map kinds:map",
    assurance: "bound confidence evaluated failed required verdict reason",
    exploration:
      "name target variant depth budget work control complete halt stoppedAt verdict candidates:candidate findings varied:varied " +
      "boundary:boundary design:definition registered:registered",
    candidate: "faults:exact verdict treatments:treatments exposures:exposure exposed issues evidence:row",
    exact: "operation kind agent invocation domain start limit ms value until calls",
    treatments: "passed failed missed",
    exposure: "applied ineffective unknown",
    varied: "after operation agent invocation trials",
    boundary:
      "baseline:row extended:extension calls:call alone eligible attempted passed violation incomplete " +
      "ineffective exposed omitted:omitted",
    extension: "after rows:row",
    call: "after operation agent invocation ordinal capability committed concurrent offers phase",
    omitted: "incompatible superset varied alone budget stopped size",
    changes:
      "name target before:side after:side verdict new:change persisting:change moved:moved masked:change " +
      "unsearched:change fixed:change unresolved:change lost:lost reasons registered:registrations manifest:entry",
    side: "variant depth budget work control complete halt verdict candidates findings",
    change: "finding faults:exact issues before after by",
    moved: "finding faults:exact issues before after earlier:earlier",
    earlier: "finding faults:exact",
    lost: "faults:exact operation agent invocation trials",
    registrations: "added:registered removed:registered",
    entry: "entry before after",
    statistics: "planned treated suppressed evaluated failed excluded distinct failure_rate wilson95",
    pool: "runs seeds verdicts verdict statistics:statistics warnings assurance:assurance",
    comparison:
      "before:statistics after:statistics difference newcombe95 verdict method warnings paired:paired " +
      "registered:registrations",
    paired: "pairs both before_only after_only neither difference newcombe95 mcnemar_p verdict",
    page: "before:run after:run comparison:comparison",
  }).map(([shape, members]) => [
    shape,
    new Map(
      members.split(" ").map((member): [string, string] => {
        const [key = "", value = "object"] = member.split(":");
        return [key, value];
      }),
    ),
  ]),
);

/** The member that tells what a whole document is, the first that it has. */
const ROOTS = [
  ["hypothesis", "definition"],
  ["results", "run"],
  ["persisting", "changes"],
  ["candidates", "exploration"],
  ["planned", "statistics"],
  ["seeds", "pool"],
  ["paired", "comparison"],
  ["comparison", "page"],
] as const;

/**
 * @internal A perturb.dev/v3 document in its canonical form (ADR 0080):
 * compact ASCII JSON whose objects follow SHAPES, whose maps and other objects
 * are in the UTF-16 order of their keys and whose numbers are ECMAScript's.
 */
export function canonicalJson(document: unknown): string {
  const root = isObject(document) ? ROOTS.find(([key]) => has(document, key))?.[1] : undefined;
  return canonicalValue(document, root ?? "document");
}

function canonicalValue(value: unknown, shape: string): string {
  if (value === null || typeof value === "boolean") return String(value);
  if (typeof value === "string") return pythonString(value);
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "number" || value instanceof Float || value instanceof JsonFloat) {
    const x = typeof value === "number" ? value : value instanceof Float ? value.value : Number(value.lexeme);
    if (!Number.isFinite(x)) throw new ValidationError("A report holds finite numbers only");
    return String(x);
  }
  if (Array.isArray(value)) return `[${value.map((item) => canonicalValue(item, shape)).join(",")}]`;
  if (typeof value !== "object") throw new ValidationError("Expected a JSON value");
  const members = value instanceof Map ? (value as ReadonlyMap<string, unknown>) : new Map(Object.entries(value));
  const listed = SHAPES.get(shape);
  const known = [...(listed?.keys() ?? [])].filter((key) => members.has(key));
  let keys = [...known, ...[...members.keys()].filter((key) => !known.includes(key)).sort()];
  const provenance = shape !== "map" && isObject(members.get("manifest"));
  if (shape !== "map" && members.has("apiVersion")) {
    keys = ["apiVersion", ...keys.filter((key) => key !== "apiVersion")];
  }
  if (provenance && shape !== "object") {
    keys = [...keys.filter((key) => key !== "manifest"), "manifest"];
  }
  const written = keys.map((key) => {
    const child = provenance && key === "manifest" ? "map" : (listed?.get(key) ?? "object");
    return `${pythonString(key)}:${canonicalValue(members.get(key), child)}`;
  });
  return `{${written.join(",")}}`;
}

/**
 * @internal A document of version, or derived from one: canonical for
 * perturb.dev/v3, else as Python's json.dumps writes it.
 */
export function evidenceJson(version: string, document: unknown, layout: Layout): string {
  return version === V3 ? canonicalJson(document) : pythonJson(document, layout);
}
