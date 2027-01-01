import type { Scenario } from "./engine.js";
import { exploreVerified, type Exploration, type ExploreOptions } from "./exploration.js";
import type { Experiment } from "./model.js";
import { readExploration } from "./reader.js";

export {
  Clock,
  Event,
  ExperimentStopped,
  FaultContext,
  Injected,
  MAX_METRICS,
  Observation,
  Port,
  Receipt,
  Run,
  Session,
  Tape,
  Trial,
  Unchanged,
  assuranceText,
  evaluate,
  phaseOf,
  phased,
  run,
  type Arm,
  type Assurance,
  type EvaluateOptions,
  type Evaluator,
  type Intervention,
  type Metrics,
  type MetricsLike,
  type OperationOptions,
  type PortOptions,
  type PortReadOptions,
  type ReadOptions,
  type Reason,
  type RunOptions,
  type Scenario,
  type Verdict,
} from "./engine.js";
export {
  SemanticPlan,
  SemanticRun,
  SemanticSearch,
  exploreSemantic,
  runSemantic,
  type SemanticOptions,
  type SemanticScenario,
  type SemanticSearchOptions,
} from "./envelope.js";
export {
  Boundary,
  Candidate,
  Exploration,
  Exposure,
  Extension,
  MAX_BUDGET,
  MAX_DEPTH,
  SearchedCall,
  Treatments,
  VariedCall,
  type CandidateVerdict,
  type ExploreOptions,
} from "./exploration.js";
export {
  BUILT_INS,
  CLOCK_LIMIT,
  Check,
  DEADLINE_MS,
  Declaration,
  Domain,
  Experiment,
  Fault,
  LEGACY,
  ProfileCase,
  Registered,
  SDK_VERSION,
  V3,
  VERSION,
  ValidationError,
  checkManifest,
  decode,
  fingerprint,
  type Capability,
  type CustomPhase,
  type FactCheckFields,
  type Outcome,
  type Phase,
  type RecordedScript,
  type RecordedTurn,
  type Sampling,
  type Slot,
} from "./model.js";
export { Decision, Fact, type FactSlots } from "./obligations.js";
export { RECORD_LIMIT, V1_RECORD_LIMIT, distill, readDocument, readExploration, readRecord } from "./reader.js";
export {
  MAX_POOL,
  claim,
  comparison,
  compareSearches,
  explain,
  exitCode,
  pool,
  report,
  reportExploration,
  reportPool,
  reportSearchComparison,
  searchLines,
  statistics,
  type Change,
  type Comparison,
  type Paired,
  type Pool,
  type PoolOptions,
  type LostCall,
  type ManifestChange,
  type Output,
  type RegisteredChange,
  type Registrations,
  type SarifOptions,
  type SearchChange,
  type SearchComparison,
  type SearchSide,
  type Statistics,
} from "./report.js";
export {
  AlreadyReversed,
  Entry,
  IdempotencyConflict,
  ReplicaView,
  RevisionConflict,
  SimLedger,
  type PostOptions,
  type ReplicaReadOptions,
  type SimLedgerOptions,
} from "./sim.js";
export { builtin } from "./targets.js";
// Registers the semantic profiles (ADR 0028) when the package loads.
import "./semantics.js";

/** Explore a design, optionally continuing a search read and verified from PATH. */
export async function explore(
  plan: Experiment,
  scenario: Scenario,
  options: ExploreOptions,
): Promise<Exploration> {
  const { resume: path, ...settings } = options;
  const resume = path === undefined ? undefined : readExploration(path);
  return exploreVerified(plan, scenario, { ...settings, ...(resume !== undefined ? { resume } : {}) });
}
