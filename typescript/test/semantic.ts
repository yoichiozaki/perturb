/**
 * The semantic profiles in tests: a case run as a perturb.dev/v3 definition,
 * and what Perturb 1.20 wrote of it in perturb.dev/v2, which no runtime writes
 * any more (ADR 0092).
 */

import { readFileSync } from "node:fs";
import { join } from "node:path";

import {
  Experiment,
  SemanticRun,
  Tape,
  builtin,
  run,
  type Intervention,
  type Run,
  type Session,
} from "../src/index.js";
import { profileOf } from "../src/model.js";
import { operations as served } from "../src/semantics.js";
import { ROOT } from "./support.js";

type Json = { [key: string]: unknown };

/** The path of a file of conformance/corpus/v2, such as records/refund-stale-fixed.json. */
export function corpus(file: string): string {
  return join(ROOT, "conformance", "corpus", "v2", ...file.split("/"));
}

/** The perturb.dev/v2 run records/<name>.json. */
export function frozen(name: string): SemanticRun {
  return SemanticRun.parse(readFileSync(corpus(`records/${name}.json`)));
}

/** A one-trial definition of the profile's case, with some fields changed. */
export function profileDefinition(profile: string, value: string, changes: Json = {}): Json {
  const spec = profileOf(profile);
  const fault = spec.fault(value);
  const delivery: Json = { operation: fault.operation, kind: fault.kind, invocation: 1 };
  if (fault.value !== null) delivery["value"] = fault.value;
  return {
    apiVersion: "perturb.dev/v3",
    name: value,
    target: profile,
    hypothesis: "The profile decides the case.",
    trials: 1,
    seed: 0,
    faults: [delivery],
    checks: spec.checks(value).map((name) => ({ kind: "attested", name })),
    profile: { name: profile, case: value },
    sampling: "scripted",
    ...changes,
  };
}

export interface ProfiledOptions {
  readonly variant?: string;
  /** The host's own agent; without it, the profile's built-in simulation runs the variant. */
  readonly scenario?: (session: Session, tape: Tape) => Promise<void>;
  readonly interventions?: Readonly<Record<string, Intervention>>;
  readonly stop?: () => boolean;
  readonly signal?: AbortSignal;
  /** Fields of the definition to change, such as trials. */
  readonly changes?: Json;
}

/** The case run on the profile's simulation, or on a scenario with the arm's tape. */
export function profiled(profile: string, value: string, options: ProfiledOptions = {}): Promise<Run> {
  const { scenario, interventions, variant = "fixed", changes = {}, ...rest } = options;
  const plan = Experiment.parse(profileDefinition(profile, value, changes), {
    custom: new Set(Object.keys(interventions ?? {})),
  });
  const workload =
    scenario === undefined
      ? builtin(profile, variant)[0]
      : async (session: Session): Promise<Record<string, number>> => {
          await scenario(session, new Tape(session));
          return {};
        };
  return run(plan, workload, {
    target: profile,
    operations: served(profile),
    variant,
    ...(interventions === undefined ? {} : { interventions }),
    ...rest,
  });
}
