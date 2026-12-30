# 0056 - Harness cases and one search

**Accepted.** The attach harness explores a request with one
`perturb.dev/v3alpha1` search, which tries the seams' faults only alone and
combines the tools'. It explores the named business cases of a harness one
search each, labels every record with a manifest, and faults a tool of another
agent by that agent
([#72](https://github.com/yoichiozaki/perturb/issues/72), part 4). It
replaces the stages of [ADR 0037](0037-attach-an-existing-agent.md).

## Context

- `explore(prompt)` ran two core explorations, called stages: every fault
  alone at depth 1, then the tools' faults combined with what was left of the
  budget. Both were `perturb.dev/v1`, because a goal compiled to an
  `evaluator` check that only `v1` has. `verify-search` and `compare-search`
  refuse `v1`, so no reader could re-verify a harness search and no pull
  request could be gated on one. Each stage had its own control, budget and
  boundary, and nothing tied the two records together.
- Parts 1 to 3 of #72 removed each reason for the stages: a goal is a `min` or
  `max` check that judges only controls ([ADR 0053](0053-checks-that-judge-only-controls.md)),
  one search can try some operations' faults only alone
  ([ADR 0054](0054-operations-tried-alone.md)), and an exploration writes
  `junit.xml` ([ADR 0055](0055-search-reports.md)).
- A product has more than one request worth exploring, such as a plan change
  and a refund. A host either built one harness per request or wrote its own
  loop, with one budget and one output folder to share between them.
- A multi-agent host lets a second agent own some tools, such as a billing
  agent's `charge`. The harness recorded every call under its own agent, so a
  fault could not name the other agent's call, and the summary did not say
  whose call failed.
- The harness took no manifest, so its records could not say which model or
  prompt revision produced them ([ADR 0052](0052-what-a-record-registered.md)).

## Decision

- **One search.** `explore(prompt)` (`ExploreAsync(prompt)`) runs one core
  `v3alpha1` exploration: one control, one budget, one boundary. It starts
  from a `fail` fault on the first operation and a `replace` fault per stale
  fixture, names the harness's seams in `alone`, and combines the tools'
  faults up to `depth`. `Search.exploration` (`Search.Exploration`) holds it,
  and `write` writes it as the core writes an exploration. `Wiring.faulted`
  is false only while the harness discovers the agent; every arm wraps every
  seam.
- **Definitions.** `run`, `explore` and every finding write `v3alpha1`
  definitions whose rules are `min` and `max` checks, a goal's with
  `"arm": "control"`. Any reader recomputes every verdict, so `verify-search`
  verifies a harness search and `compare-search` compares two. `reproduce`
  still accepts a `v1` finding with `historical=True`; without it, the goal's
  `evaluator` check is a drift from the goal the harness states.
- **Cases.** `case(name, prompt)` (`Case(name, prompt)`) states a business
  case. `explore()` without a prompt runs one search per case, in the order
  they were stated, each with the whole budget. A case's definition is named
  after the case and targets the harness, so a search of one case compares
  with a later search of the same case. The search of all cases holds each in
  `cases` (`Cases`): its verdict is the worst of theirs, its control passes
  only if every case's control passed, and its findings and groups are theirs
  in order, numbered within each case. `write(directory)` writes each case to
  a folder of its name, claims every such folder before writing any, and
  refuses a folder that holds `run.json`, `pool.json` or `explore.json`: a
  folder of cases holds no evidence of its own. A case name is a label;
  duplicates, two names that differ only in case, a trailing dot, a Windows
  device name and an empty prompt are refused when the case is stated. The
  prompt is never recorded.
- **Agents.** `Tool.agent` (`Tool.Agent`) names the agent that owns a tool.
  `wire_tools(wiring, functions, agent=...)` and
  `wiring.Tool(name, call, description, agent)` offer the tool with it and
  record its calls under it, so a fault names that agent's call. The
  capability report shows `by <agent>` and a finding's trigger names the
  agent when it is not the harness's. The name must be a label.
- **Manifest.** `attach(..., manifest=...)` (`HarnessOptions.Manifest`)
  labels every run and exploration of the harness. It is validated as the
  core validates a manifest when the harness is attached.
- **Summary.** A search ends with one line: `Searched N candidates of up to
  D faults, trying faults on model only alone; complete.`, or `incomplete:`
  with what ended it (the budget, a stop or the size limit) and how many
  discovered candidates were still pending. A search of cases starts with
  `Perturb explored N cases of <harness> (<variant>): <verdict>.` and then
  prints each case's summary, whose subject is `<harness>, case <name>`.

## Consequences

- Python `Stage` and C# `Stage`, `Search.stages`, `Search.skipped`,
  `Search.Stages` and `Search.Skipped` are gone. A harness writes `explore.json`, `explore.html`,
  `junit.xml` and its findings at the root of its folder, not under
  `stage-N`. A test that read `stage-1/explore.json` reads `explore.json`.
- The reference application's searches find what the stages found: 17
  findings in 4 groups with the naive policy, 3 in 1 with the guarded one and
  none with the enforced one, identically in Python and C#. One search runs
  136, 155 and 155 candidates. With the naive search as the baseline,
  `compare-search` passes the guarded one with 17 fixed, 3 masked and none
  new, and reports the way back as 17 new findings. `conformance/adapters.py`
  verifies the six searches the two reference suites write and compares eight
  pairs, across writers, in the three command lines, and requires the same
  lines from each.
- On the workstation the Python reference suite takes about 576 s and the C#
  one 79 s; each policy is explored once per suite and shared by its tests.
- `conformance/mutations.py` replaces the eight Python and seven C# stage
  controls with 23 Python and 22 C# controls on the search, the cases, the
  agents and the manifest, and retargets one C# control on the failed
  control's lines. All are caught.

## Alternatives considered

- **One search over every case.** A definition has one scenario, so a search
  over several requests would need a new record shape, and one budget would
  favor the first case. A search per case keeps every record a plain
  exploration that the existing readers verify and compare.
- **Cases as a parameter of `explore`.** A list passed to each call would not
  let `capabilities()` and the folder checks see the names before any arm
  runs, and two calls could pass different lists to one harness.
- **Keep `v1` for the harness.** Its searches would stay unverifiable and
  outside the pull-request gate, which is what #72 is for.
