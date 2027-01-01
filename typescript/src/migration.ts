/**
 * perturb migrate: a definition of an earlier contract in the current one,
 * with each change that can alter its verdict (ADR 0083). Records are never
 * migrated: they keep the contract they were made in (ADR 0020).
 */

import { EOL } from "node:os";

import { SEMANTIC, SemanticPlan } from "./envelope.js";
import {
  BUILT_INS,
  Experiment,
  LEGACY,
  PREVIEW,
  V3,
  VERSION,
  ValidationError,
  apart,
  decode,
  isObject,
  profileOf,
  utf8,
  type JsonObject,
} from "./model.js";
import { pythonJson } from "./report.js";

/** The contract perturb migrate writes. */
export const TARGET = V3;

export const SAMPLING =
  "sampling: now required; set to scripted, so compare judges a change by the " +
  "exact method and warns of attrition, and pool refuses --bound";

export const CRASHES =
  "crashes: a treatment that ends on an unhandled fault after every rule " +
  "applied counts as failed in statistics, comparisons and pools";

/** A definition's fields in the order the three SDKs write them. */
const ORDER = [
  "apiVersion",
  "name",
  "target",
  "hypothesis",
  "trials",
  "seed",
  "max_calls",
  "deadline_ms",
  "faults",
  "checks",
  "facts",
  "profile",
  "sampling",
  "tolerance",
  "confidence",
  "domains",
  "script",
];

function refuse(message: string): never {
  throw new ValidationError(message);
}

/**
 * One definition in {@link TARGET}: the apiVersion it was read in, the
 * migrated design and each change that can alter its verdict.
 */
export class Migration {
  constructor(
    readonly source: string,
    readonly plan: Experiment,
    readonly changes: readonly string[],
  ) {}

  /** Whether the definition was already in {@link TARGET} as written. */
  get current(): boolean {
    return this.source === TARGET && this.changes.length === 0;
  }

  /**
   * The migrated definition as run reads it: indented when the file, with the
   * platform's line ends, holds at most 64 KiB, else compact.
   */
  text(): string {
    const written = this.plan.definition();
    // A field missing from the order fails here rather than in the migrated file.
    const unplaced = Object.keys(written).find((key) => !ORDER.includes(key));
    if (unplaced !== undefined) refuse(`The migrated definition has no place for ${unplaced}`);
    const definition: JsonObject = {};
    for (const key of ORDER) if (Object.hasOwn(written, key)) definition[key] = written[key];
    const indented = pythonJson(definition, "indented");
    if (indented.length + (indented.split("\n").length - 1) * (EOL.length - 1) <= 65536) return indented;
    const compact = pythonJson(definition, "compact");
    if (compact.length > 65536) {
      refuse(`The migrated definition takes ${compact.length} bytes even compact, and run reads at most 65,536`);
    }
    return compact;
  }
}

/**
 * Read a definition of perturb.dev/v1alpha1, v1, the preview v3alpha1 or v3,
 * or a perturb.dev/v2 plan, which becomes a profile definition, and write it in
 * {@link TARGET}. A record is refused.
 */
export function migrate(data: Uint8Array): Migration {
  if (data.length > 65536) refuse("Definition exceeds 64 KiB");
  const value = decode(utf8(data));
  if (Object.hasOwn(value, "design")) {
    refuse("This is a record, not a definition: a record keeps the contract it was made in and is never migrated");
  }
  const version = value["apiVersion"];
  if (version === SEMANTIC) return fromPlan(value);
  if (version !== LEGACY && version !== VERSION && version !== PREVIEW && version !== V3) {
    refuse(`Migrate a definition of ${LEGACY}, ${VERSION}, ${PREVIEW} or ${V3}, or a ${SEMANTIC} plan`);
  }
  const custom = new Set<string>();
  const faults = value["faults"];
  for (const f of Array.isArray(faults) ? faults : []) {
    if (isObject(f) && typeof f["kind"] === "string" && !BUILT_INS.has(f["kind"])) custom.add(f["kind"]);
  }
  const changes = Object.hasOwn(value, "sampling") ? [] : [SAMPLING];
  // The preview has V3's fields under another name, and could leave its
  // sampling unstated, as a V3 definition cannot.
  if (version === PREVIEW || version === V3) {
    const definition = { sampling: "scripted", ...value, apiVersion: TARGET };
    return new Migration(version, Experiment.parse(definition, { custom }), changes);
  }
  const plan = Experiment.parse(value, { custom });
  const migrated = new Experiment(
    plan.name,
    plan.target,
    plan.hypothesis,
    plan.faults,
    plan.checks,
    plan.trials,
    plan.seed,
    plan.maxCalls,
    plan.deadlineMs,
    TARGET,
    "scripted",
  );
  return new Migration(version, Experiment.parse(migrated.definition(), { custom }), [...changes, ...earlier(plan)]);
}

/**
 * What runs of a v1 design do differently in v3: where a response_loss limit
 * is consumed, what an effect that changed nothing makes of the arm, which
 * rules may not share a phase and how a crash counts (ADR 0020).
 */
function earlier(plan: Experiment): string[] {
  const faults = plan.faults;
  const changes: string[] = [];
  faults.forEach((f, n) => {
    if (f.kind === "response_loss") {
      changes.push(
        `fault ${n + 1} (response_loss): its limit is consumed when the write commits, not when the call is selected`,
      );
    } else if (f.kind !== "fail" && f.kind !== "timeout" && f.kind !== "delay") {
      changes.push(`fault ${n + 1} (${f.kind}): an arm where it changes nothing is Not Exercised, not Passed`);
    }
  });
  // A custom effect continues past its phase, so a later rule on the call may
  // act in the same one: another custom kind, or replace at dispatch.
  faults.forEach((a, i) => {
    if (BUILT_INS.has(a.kind)) return;
    faults.slice(i + 1).forEach((b, k) => {
      if (
        b.operation === a.operation &&
        (!BUILT_INS.has(b.kind) || b.kind === "replace") &&
        !apart(a, b, plan.maxCalls)
      ) {
        changes.push(
          `faults ${i + 1} (${a.kind}) and ${i + k + 2} (${b.kind}) on ${a.operation}: ` +
            "refused if both act in one phase of a call",
        );
      }
    });
  });
  changes.push(CRASHES);
  return changes;
}

/** A perturb.dev/v2 plan as the profile definition that runs its case. */
function fromPlan(value: JsonObject): Migration {
  if (Object.hasOwn(value, "cases")) {
    refuse(`A ${SEMANTIC} search of several cases is no one definition: migrate a plan of each case`);
  }
  const plan = SemanticPlan.from(value);
  const spec = profileOf(plan.profile);
  const fault = spec.fault(plan.case);
  const design = new Experiment(
    plan.case,
    plan.profile,
    `Profile ${plan.profile} holds under case ${plan.case}`,
    [fault],
    [],
    plan.trials,
    plan.seed,
    64,
    plan.deadlineMs,
  );
  const definition: JsonObject = {
    ...design.definition(),
    checks: spec.checks(plan.case).map((name) => ({ kind: "attested", name })),
    apiVersion: TARGET,
    profile: { name: plan.profile, case: plan.case },
    sampling: "scripted",
  };
  const custom = new Set(BUILT_INS.has(fault.kind) ? [] : [fault.kind]);
  return new Migration(SEMANTIC, Experiment.parse(definition, { custom }), [SAMPLING, ...earlier(design)]);
}
