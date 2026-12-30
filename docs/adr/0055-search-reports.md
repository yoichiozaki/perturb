# 0055 - An exploration's JUnit report and the comparison page

**Accepted.** `explore` writes `junit.xml` beside `explore.json`, with one
testcase for the search and one failing testcase per finding. `compare-search`
writes `changes.html` beside `changes.json` and `changes.xml`, a standalone page
of what the command lines print. All three runtimes write both files byte for
byte alike ([#72](https://github.com/yoichiozaki/perturb/issues/72)).

## Context

- A CI job that explores an agent had only the exit code and `explore.html`.
  Test reporters read JUnit, and `run` already writes a `junit.xml`. A search
  that found nothing because the budget ended it looked like a pass in any
  report that ignored the exit code.
- `compare-search` wrote `changes.json` for tools and `changes.xml` for test
  reporters. A reviewer of a pull request had no page to open, unlike `run`
  and `explore`, whose HTML reports CI jobs publish as artifacts.
- Part 4 of #72 writes one folder per business case with these files, so the
  harness needs them first.

## Decision

- `junit.xml` is a suite named after the definition, with the target as each
  testcase's class name. Its first testcase, `search`, fails with message
  `violation` when the control violated a check. Otherwise it is an error with
  message `incomplete` when the search cannot vouch for what it did not find.
  The reasons are those `compare-search` states for a later search, without
  "later", and the size of `explore.json` when the size ended the search, as
  the command lines' summary already says. Each finding follows in order, named
  by its faults as in `changes.xml`, with a failure whose message is its
  `finding-N.json` and whose text is its issues.
- The suite therefore fails exactly when the CLI exits 1 and holds an error
  whenever it exits 3. A search with findings that a budget also cut is a
  violation with an error: both are true.
- `changes.html` embeds the `changes.json` document, as `explore.html` embeds
  `explore.json`, and its functions compute the lines that `search_lines`,
  `SearchComparison.Lines` and `searchLines` return. The page groups them in
  sections: new, persisting, masked, unsearched, fixed and unresolved
  findings, lost calls, reasons, registrations and manifest entries.
- A writer of another output removes `changes.html` from a reused folder, as it
  removes `changes.json` and `changes.xml`. The harness's stage folders hold
  `junit.xml` too, so its cleanup of stale stage folders accepts it. (Since
  [ADR 0056](0056-harness-cases.md) the harness writes one search and has no
  stage folders.)

## Consequences

- Publishing `junit.xml` from an `explore` job shows each finding as a failed
  test, named by the faults that reproduce it, and a cut search as an error.
- `changes.html` ships in the wheel and the npm package and is embedded in the
  `Perturb` assembly. Its header carries the `@fluentui/tokens` notice, as
  `explore.html` does.
- `conformance/compare.py` requires the three command lines to write the same
  `junit.xml` and `changes.html` bytes. It checks that each suite's failures
  name the findings, and that `changes.html` embeds `changes.json`. A Node
  suite runs the page's own functions on nine real comparisons and requires
  every line `searchLines` prints, with every section drawn at least once.
- No record changes. A folder written before this change has no `junit.xml`
  or `changes.html` until it is written again.

## Alternatives considered

- **Reuse `changes.xml`'s cases for an exploration.** A lone search has no
  earlier side, so "new", "fixed" and the rest do not apply. Its findings are
  failures, and why it cannot vouch is the one error.
- **Pass a cut search.** A reporter would show green for a search that never
  ran the set that breaks the agent. The exit code says 3, and the report says
  the same.
- **Render the page from the lines.** The page would parse text it can compute
  from the document, and a reader could not check it against `changes.json`.
