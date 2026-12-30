# 0039 - Compare two searches in a pull request

**Accepted.** `perturb compare-search BEFORE AFTER` compares two verified
`v3alpha1` explorations of the same experiment definition. It writes
`changes.json` and a JUnit `changes.xml`, and fails only when the later search
finds a fault set the earlier one did not, or when the later control itself
violates the check. It exits 1 for a new finding, 3 for an incomplete later
search and 0 otherwise. Python, C# and TypeScript implement it natively and
write the same bytes.

## Context

`perturb explore` ([ADR 0009](0009-fault-exploration.md)) searches combinations
of faults and fails when any candidate violates the check. That is the right
gate for a new agent, and the wrong one for a team that already knows about
some findings: every pull request fails until all of them are fixed, so the
gate is switched off. The ROADMAP's adoption section asked for a gate that
fails a pull request only for a regression it introduced.

A team can build that gate itself with a mock library, a retry policy and a
fixture per known failure (see [Build or adopt](../build-or-adopt.md)), but
it then has to decide what "the same failure" means, keep the list of known
failures by hand, and trust a baseline nobody verified. A baseline that can be
edited by hand is an allow-list for regressions.

## Decision

- **Inputs.** Both files must be `v3alpha1` explorations, each verified exactly
  as `verify-search` verifies it: the design, every candidate's record and the
  derivations from them. A `v1` exploration is refused, because its findings
  cannot be rederived. Both designs must be equal apart from the redacted
  hypothesis; a comparison of two different experiments is refused with
  "Compare searches of the same executable experiment definition".
- **Identity of a finding.** A finding is its exact fault set: the set of
  `(operation, kind, agent, invocation, ms, value)` of its faults. Its status
  in a search is the verdict of the first candidate with that set, or `not
  run`. Exact sets keep the comparison mechanical and identical across
  runtimes; no heuristic decides that two different faults are "the same
  bug".
- **Classification.**
  - A later finding is `persisting` if its set violated before, and `new`
    otherwise. This includes a set the earlier search did not run, so a
    change that makes the agent call a tool more often and fail on the new
    call is new. The amendment below separates sets the earlier search
    skipped or could not reach.
  - An earlier finding is `fixed` if its set passed later, and `unresolved`
    if it was incomplete or not run. An unresolved finding is reported, not
    counted as fixed.
- **Verdict.** `violation` when there is a new finding or the later control
  violates the check; else `incomplete` when the later control did not pass,
  the later search ran no candidate, a budget or stop cut it, or a later
  candidate did not finish with evidence; else `passed`. A persisting finding
  does not fail the comparison: it failed before this change, and the earlier
  exploration already reports it.
- **Outputs.** `changes.json` follows [changes.schema.json](../../spec/changes.schema.json).
  `changes.xml` is a JUnit suite with one `search` testcase and one testcase
  per change, so a CI system shows a new finding as a failed test and a known
  one as a skipped test. Writing refuses a folder that holds `run.json`,
  `pool.json` or `explore.json`, and every report writer removes a stale
  `changes.json` and `changes.xml`, as it already removes `comparison.json`
  and `pool.json`.
- **Parity.** `conformance/compare.py` explores `experiments/explore/refund-gate.json`
  in every CLI and checks four comparisons (a regression, a repair, a known
  finding and a cut search) and three refusals across every pair of runtimes
  byte for byte, and checks the output against the schema. Mutation controls
  in all three runtimes cover classification, verdict, identity, refusal,
  JUnit and stale-file removal.

## Consequences

- A pull request can run `perturb explore DEFINITION --out after` and
  `perturb compare-search baseline/explore.json after/explore.json`, keep the
  baseline as an artifact of the main branch or a committed file, and publish
  `changes.xml` to the CI's test report.
- The exact identity is strict, and an invocation counts one agent's calls of
  one operation from the start of the run. If a change adds such a call before
  the one that fails, the failure moves to the next invocation: the old fault
  set now names the added call and is reported `fixed` when that call recovers
  (`persisting` when it fails too, `unresolved` when its candidate did not
  finish), and the same failure on the shifted call is `new`, so the gate
  still fails. A reviewer reads a `fixed` finding next to the new ones;
  matching by operation alone would hide real regressions.
- A finding whose call is gone, because the agent stopped making it or makes
  fewer calls of that operation before it, is `unresolved`, not `fixed`: its
  fault set did not run.
- Exploration tries only the faults and boundaries that the definition offers.
  A comparison cannot find a failure that neither search could produce.

## Amendment: what the earlier search could not see (#53)

The first classification called every later finding whose fault set the
earlier search had not run `new`. That failed the pull request that fixed the
agent: a search skips every superset of a finding, so when a fix removes
`{A}`, the later search runs `{A, B}` for the first time. Fixing
`experiments/attempts/inflight.json` reported six new findings, four of them
pairs that contain a finding of the broken agent. Searches with different
settings disagreed too: a baseline at `--depth 1` against `--depth 2` reported
four new findings, and an upgrade of Perturb can change the defaults. And
coverage could vanish without a word: when a change made a call vary between
trials, the later search stopped placing faults on it and the comparison
passed.

- **Masked.** A later finding whose set the earlier search did not run, and
  that contains the sets of earlier findings, is `masked`; `by` numbers those
  findings. It does not fail the comparison. When it breaks a check none of
  them broke (the checks are the `check-N` and `unhandled` issues), the reason
  `N later findings break another check than the findings that hid them`
  leaves the comparison `incomplete`: the earlier search could not have told
  whether that check held.
- **Unsearched.** A later finding the earlier search could not cover is
  `unsearched`, with the reason `the earlier search could not cover N later
  findings: explore the baseline again with the same depth, budget and kinds`.
  That is when the earlier status is `not run` or `incomplete` and the set has
  more faults than the earlier `depth`, holds a kind the earlier search did not
  register, the earlier search is not `complete`, or one of its `incomplete`
  candidates is the set or a subset of it (an incomplete candidate is never
  extended). Each side now states its `depth` and `budget`.
- **New obligation.** A later finding whose set violated before is `new` when
  it breaks a check the earlier finding did not, with `before: violation`;
  otherwise it is `persisting`.
- **Lost.** A call the earlier search placed faults on after a fault set (or
  after the control) is `lost` when the later search lists it as `varied`
  after the same set, with the reason `N calls that the earlier search covered
  now vary`. A call the later agent no longer makes is not lost: its findings
  are `unresolved`, as before.
- **Outputs.** `changes.json` gains `masked`, `unsearched` and `lost`, and
  `changes.xml` writes a masked finding as skipped and an unsearched finding
  or a lost call as an error.
- **Parity.** The built-in target `canary` and
  [`experiments/compare`](../../experiments/compare) show the cases. Its fixed
  agent retries a failed notification once, so the broken agent's findings on
  the first notification are fixed and the four pairs of failures are masked
  by the same check (exit 0). With two trials the fixed agent sends every
  second refund to a new payments API, so `issue_refund #1` is lost (exit 3).
  `conformance/compare.py` checks these, the in-flight fix (2 new, 4 masked of
  another check, exit 1), depth 1 against 2 (4 unsearched, exit 3), a cut
  earlier search (exit 3) and a removed call (exit 0) in all three CLIs.

## Not done

- The attach harness ([ADR 0037](0037-attach-an-existing-agent.md)) writes
  each stage's `explore.json` from `v1` experiments, so `compare-search`
  refuses them. Moving the harness to `v3alpha1` would let the same gate run
  on an existing agent. (Done in [ADR 0056](0056-harness-cases.md).)
- There is no HTML view of a comparison; the JUnit file and the terminal lines
  are the review surface. (Done in [ADR 0055](0055-search-reports.md):
  `changes.html`.)
