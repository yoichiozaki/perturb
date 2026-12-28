/**
 * Portable definitions. Validate both wire inputs and SDK-created plans.
 *
 * The TypeScript engine implements the language-neutral contract in
 * spec/contract.md for perturb.dev/v1 and perturb.dev/v3alpha1 definitions
 * (and reads perturb.dev/v1alpha1 records). Facts, semantic profiles and
 * failure domains are refused with a clear error until a later slice adds
 * them (ROADMAP.md, TypeScript track): refusing what it cannot verify keeps
 * every accepted definition and record exact.
 */

import { createHash } from "node:crypto";
import { openSync, readSync, closeSync } from "node:fs";

export const VERSION = "perturb.dev/v1";
export const LEGACY = "perturb.dev/v1alpha1";
/** Opt-in evidence contract for 2.0: every injection and commit names its call. */
export const V3 = "perturb.dev/v3alpha1";
export const SDK_VERSION = "0.1.0";
export const DEADLINE_MS = 300000;
export const LEGACY_BUILT_INS: ReadonlySet<string> = new Set([
  "fail",
  "timeout",
  "delay",
  "response_loss",
  "replace",
]);
export const BUILT_INS: ReadonlySet<string> = new Set([
  ...LEGACY_BUILT_INS,
  "defer",
  "outage",
]);

export type Capability = "read" | "write" | "call";
/**
 * Where an effect acts on a call. Any number of admit effects run in order
 * before the call is sent; at most one effect acts in each later phase.
 */
export type Phase = "admit" | "dispatch" | "response" | "acknowledge";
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

/** A feature of the contract this SDK does not implement yet. */
export function unsupported(feature: string): never {
  refuse(
    `${feature} is not supported by the TypeScript SDK yet; use the Python or ` +
      ".NET SDK (ROADMAP.md, TypeScript track)",
  );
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
  /sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.|AKIA[0-9A-Z]{16}|xox[abprs]-|-----BEGIN/;
const SECRET_PHRASE = /accountkey=|sharedaccesssignature|sig=|password=|pwd=|bearer /i;

/**
 * Validate host provenance labels. Values are recorded verbatim, so keys and
 * values that look like credentials are refused; record a fingerprint instead.
 */
export function checkManifest(
  entries: Readonly<Record<string, string>>,
): Record<string, string> {
  const pairs = Object.entries(entries);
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
      SECRET_PHRASE.test(value)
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
  ) {}

  static parse(
    item: unknown,
    custom: ReadonlySet<string> = new Set(),
    legacy = false,
  ): Fault {
    if (isObject(item) && get(item, "kind") === "outage") {
      if (legacy) refuse(`An outage needs apiVersion ${V3}`);
      unsupported("An outage of a failure domain (ADR 0030)");
    }
    const obj = fields(
      item,
      "kind operation",
      "agent after invocation chance start end limit ms value",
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
          "response_loss, defer or outage, or register a custom kind (custom when " +
          "loading, interventions when running)",
      );
    }
    if ((kind === "delay") !== has(obj, "ms") || (kind === "replace") !== has(obj, "value")) {
      refuse("Only delay needs ms; only replace needs value");
    }
    const start = integer(has(obj, "start") ? obj["start"] : 1, 1, 256);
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
      has(obj, "ms") ? integer(obj["ms"], 1, legacy ? 1000 : 60000) : null,
      opt(obj, "value"),
    );
  }

  document(): JsonObject {
    const doc: JsonObject = { operation: this.operation, kind: this.kind };
    if (this.agent !== null) doc["agent"] = this.agent;
    if (this.after !== null) doc["after"] = this.after;
    if (this.invocation !== null) doc["invocation"] = this.invocation;
    doc["chance"] = this.chance;
    doc["start"] = this.start;
    doc["end"] = this.end;
    doc["limit"] = this.limit;
    if (this.ms !== null) doc["ms"] = this.ms;
    if (this.value !== null) doc["value"] = this.value;
    return doc;
  }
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

export class Check {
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
    /** A committed check (v3alpha1): the write whose commits the metric names. */
    readonly operation: string | null = null,
  ) {}

  static parse(item: unknown, legacy = false): Check {
    if (!isObject(item)) refuse("Each check must be an object");
    const kind = label(get(item, "kind"));
    if (kind === "committed") {
      const d = fields(item, "kind operation metric");
      return new Check(kind, label(d["metric"]), null, null, null, null, null, null, null, null, label(d["operation"]));
    }
    if (kind === "count" || kind === "permits") {
      if (legacy) refuse(`Facts and fact checks need apiVersion ${V3}`);
      unsupported("A fact check (ADR 0026)");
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
      const d = fields(item, "kind metric limit");
      return new Check(kind, label(d["metric"]), integer(d["limit"], 0, 1000000));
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
      fields(item, "kind name");
      refuse("An attested check needs a profile: the profile's SDK evaluator decides it");
    }
    return refuse(
      "Expected max, min, require, before, within" +
        (legacy
          ? ""
          : ", agrees, changed, evaluator, committed, count, permits or attested"),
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
    ];
    for (const [key, value] of entries) {
      if (value !== null) doc[key] = value;
    }
    return doc;
  }
}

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
  if (kind !== undefined && kind !== "scripted" && kind !== "independent") {
    refuse("Use sampling scripted or independent");
  }
  if (has(obj, "tolerance") && kind !== "independent") {
    refuse(
      "A tolerance needs independent sampling: scripted trials repeat one path " +
        "and rule out no failure rate",
    );
  }
  if (has(obj, "confidence") && !has(obj, "tolerance")) {
    refuse("A confidence needs a tolerance");
  }
  if (!has(obj, "tolerance")) {
    return [kind === undefined ? null : (kind as Sampling), null, null];
  }
  return [
    "independent",
    integer(obj["tolerance"], 10, 9999),
    integer(has(obj, "confidence") ? obj["confidence"] : 9500, 5000, 9999),
  ];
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
    readonly sampling: Sampling | null = null,
    readonly tolerance: number | null = null,
    readonly confidence: number | null = null,
  ) {}

  /** Load a definition file of at most 64 KiB. */
  static load(path: string, options: { custom?: ReadonlySet<string> } = {}): Experiment {
    const data = boundedRead(path, 65536, "Experiment");
    return Experiment.parse(decode(utf8(data)), options);
  }

  static parse(value: unknown, options: { custom?: ReadonlySet<string> } = {}): Experiment {
    const custom = options.custom ?? new Set<string>();
    const legacy = isObject(value) && get(value, "apiVersion") === LEGACY;
    const obj = fields(
      value,
      "apiVersion name target hypothesis trials seed faults checks",
      legacy
        ? "max_calls"
        : "max_calls deadline_ms facts profile sampling tolerance confidence domains",
    );
    const version = obj["apiVersion"];
    if (version !== VERSION && version !== LEGACY && version !== V3) {
      refuse(`Use apiVersion ${VERSION}`);
    }
    const hypothesis = obj["hypothesis"];
    if (
      typeof hypothesis !== "string" ||
      hypothesis.trim() === "" ||
      !/^[ -~]{1,256}$/.test(hypothesis)
    ) {
      refuse("State the hypothesis in 1..256 printable ASCII characters");
    }
    const faults = items(obj["faults"], 16).map((f) => Fault.parse(f, custom, legacy));
    // A profile decides its attested checks, so it is refused before they are read.
    if (has(obj, "profile")) {
      if (version !== V3) {
        refuse(`A profile needs apiVersion ${V3}: earlier records keep no facts`);
      }
      unsupported("A semantic profile (ADR 0028)");
    }
    const checks = items(obj["checks"], 32).map((c) => Check.parse(c, legacy));
    if (version !== V3 && checks.some((c) => c.kind === "committed")) {
      refuse(
        `A committed check needs apiVersion ${V3}: earlier records do not name ` +
          "the call that committed",
      );
    }
    if (has(obj, "facts")) {
      if (version !== V3) {
        refuse(`Facts and fact checks need apiVersion ${V3}: earlier records keep no facts`);
      }
      unsupported("Declared facts (ADR 0026)");
    }
    const [kind, tolerance, confidence] = sampling(obj);
    const deadlineMs = integer(
      has(obj, "deadline_ms") ? obj["deadline_ms"] : DEADLINE_MS,
      100,
      3600000,
    );
    faults.forEach((f, n) => {
      if (f.ms !== null && f.ms >= deadlineMs) {
        refuse(`Fault ${n + 1}: the delay must be shorter than deadline_ms`);
      }
    });
    if (has(obj, "domains")) {
      if (version !== V3) {
        refuse(
          `Domains and outages need apiVersion ${V3}: earlier records keep no virtual time`,
        );
      }
      unsupported("Failure domains (ADR 0030)");
    }
    const replaced = new Set(faults.filter((f) => f.kind === "replace").map((f) => f.operation));
    const conflict = faults
      .filter((f) => f.kind === "response_loss" && replaced.has(f.operation))
      .map((f) => f.operation)
      .sort()[0];
    if (conflict !== undefined) {
      refuse(
        `Operation '${conflict}' cannot use both replace (read) and response_loss (write)`,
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
    );
  }

  /** The same definition with another hypothesis, as a record redacts it. */
  withHypothesis(hypothesis: string): Experiment {
    return new Experiment(
      this.name,
      this.target,
      hypothesis,
      this.faults,
      this.checks,
      this.trials,
      this.seed,
      this.maxCalls,
      this.deadlineMs,
      this.apiVersion,
      this.sampling,
      this.tolerance,
      this.confidence,
    );
  }

  /**
   * Expanded form, in the definition's own contract unless version names
   * another. It refuses a design the legacy form cannot express, and any change
   * into or out of v3alpha1, whose runs record different evidence.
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
      trials: this.trials,
      seed: this.seed,
      max_calls: this.maxCalls,
    };
    if (version !== LEGACY) doc["deadline_ms"] = this.deadlineMs;
    doc["apiVersion"] = version;
    if (this.sampling !== null) doc["sampling"] = this.sampling;
    if (this.tolerance !== null) doc["tolerance"] = this.tolerance;
    if (this.confidence !== null) doc["confidence"] = this.confidence;
    return doc;
  }

  /**
   * Bind the definition to a target, its operations and the host's
   * registrations. A v3alpha1 definition whose rules could put two effects in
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
    this.faults.forEach((f, index) => {
      const n = index + 1;
      const cap = operations.get(f.operation);
      if (cap === undefined) {
        refuse(`Fault ${n} targets '${f.operation}'; register that operation before running`);
      }
      if (f.kind === "response_loss" && cap !== "write") {
        refuse(`Fault ${n}: response_loss requires a write with a commit receipt`);
      }
      if (f.kind === "replace" && cap !== "read") {
        refuse(`Fault ${n}: replace requires a read boundary returning a label`);
      }
      if (f.ms !== null && f.ms >= this.deadlineMs) {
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
      if (c.kind === "committed" && operations.get(String(c.operation)) !== "write") {
        refuse(
          `Check ${n}: committed names '${c.operation}', which must be a registered write`,
        );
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
   * kind continues past its phase; replace and response_loss end the call.
   */
  private refusePhases(declared: ReadonlyMap<string, Phase>): void {
    const phase = (kind: string): Phase =>
      kind === "replace"
        ? "dispatch"
        : kind === "response_loss"
          ? "acknowledge"
          : (declared.get(kind) ?? "admit");
    this.faults.forEach((a, i) => {
      const shared = phase(a.kind);
      if (shared === "admit" || BUILT_INS.has(a.kind)) return;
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
