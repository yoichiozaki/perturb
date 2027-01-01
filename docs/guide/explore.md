# Explore faults

A definition tests the faults you planned. Exploration tests the faults at every call the agent makes, alone and in combination, against the definition's checks ([ADR 0009](../adr/0009-fault-exploration.md)):

```powershell
perturb explore experiments\explore\refund.json --variant broken --depth 2 --budget 256 --out found
```

For a longer v3 search, run independent candidates concurrently and continue a
verified cut with a larger candidate budget:

```powershell
perturb explore experiments\budget\search-down.json --depth 3 --budget 20 --parallel 8 --out cut
perturb explore experiments\budget\search-down.json --depth 3 --budget 256 --parallel 8 --resume cut\explore.json --out continued
```

`--parallel` accepts 1 through 64 and defaults to 1. Results commit in proposal
order regardless of completion order. `--resume` verifies the earlier record and
requires the same design, registrations, target, variant, depth and `alone`
settings; it rejects v1 records and a budget below the recorded candidate count.
Neither option is written to the record. At a cut, speculative results do not
become candidates or findings; the remaining proposals are counted as in a
serial search. A harness running in parallel needs a fresh environment and agent
object for every arm; a factory that returns an earlier one ends the search with
`HarnessError` (`HarnessException`) and no result.

To resume a harness search, state a `workload` where you build the harness:

```python
harness = attach(build, environment=Shop, send=send, workload=f"refund-agent@{commit}/enforced")
```

In C# it is `HarnessOptions.Workload`, and in TypeScript the `workload` option.
It must name everything that decides what an arm does: the agent's code and
variant, model and settings, tools, starting data and measures. Perturb trusts
it and only compares it, so change it whenever one of them changes. A resume is refused without a workload, or when the
workload, prompt or a manifest entry differs from the saved search. The record
holds fingerprints of the workload and prompt, not their text. `gate` does not
accept `--resume`.

In TypeScript `harness.explore(null, { cases: ["refund"], resume })` keeps the
saved proposal budget. To continue farther, pass `work` in the same options
object. Raising the limit does not relax the workload or prompt check.

```python
from pathlib import Path

from perturb import explore
from perturb.reporting import report_exploration

found = await explore(plan, scenario, target="refund", operations=ops, depth=2, budget=256)
report_exploration(found, Path("found"))
```

```csharp
var found = await runner.ExploreAsync(plan, "fixed", depth: 2, budget: 256);
Reports.WriteExploration(found, "found");
```

1. Explore runs the definition's control arms once, one per trial, and not its treatments, which are not candidates ([#54](https://github.com/yoichiozaki/perturb/issues/54)). The controls must pass; their trace lists the calls. A call is the k-th invocation of an operation by an agent.
2. Each candidate is the definition with its faults replaced by exact faults (`operation`, `agent`, `invocation`, and `ms` or `value`), with the same checks, trials, seed and limits. `fail`, `timeout` and `response_loss` go on every call they can affect: `response_loss` only on a write that committed. `defer` goes on every call made inside a gather with another member, and each registered custom kind on every call whose adapter offers it: the HTTP adapters offer `cut` on every request and `content_filter`, `forbidden`, `malformed_arguments`, `prompt_filter`, `refusal`, `repeated_call`, `stream_error`, `truncate`, `unauthorized`, `unknown_tool` and `wrong_type_arguments` on every Chat Completions or Responses request, and the MCP wire adapters `session_lost` and `rpc_error` on every tool call ([ADR 0012](../adr/0012-exploring-cuts-and-orders.md), [ADR 0013](../adr/0013-model-response-faults.md), [ADR 0014](../adr/0014-content-filters-through-frameworks.md), [ADR 0068](../adr/0068-model-and-protocol-faults.md)). Every other fault of the definition, such as a `replace` value or a `delay`, goes on every call of its own operation (and agent, if it names one), because a replace value is a value of that read's type. So a definition's faults double as the vocabulary of the search: add a `replace` fault for each value worth trying. A `defer` in the definition adds nothing, as its signals add nothing.

   In a `perturb.dev/v3alpha1` search the vocabulary also says how long a failure lasts ([ADR 0061](../adr/0061-failures-that-last-in-the-search.md)). A `fail` or `timeout` rule with no `invocation` and a `limit` above 1 goes on every call of its operation as a failure that lasts from that call, `{"operation", "kind", "agent", "start", "limit"}`, failing up to `limit` calls. An `outage` rule goes on every call into its domain as the outage from that call, with the rule's `limit`, `ms` and `until`. `start` is the call's number in the arm, so these go only on calls that every arm made at the same number. A failure that lasts from a call contains the single fail there: it does not run when that fail is already a finding. The search places neither unless the definition names it, because a failure that never ends fails every goal whatever the agent does. Add `{"operation": "search", "kind": "fail", "limit": 3}` to ask whether the agent survives three failed searches in a row.

   A declared `late` or `redeliver` applies only at a write that committed in every arm. Two `late` rules that wait for different numbers of `calls` give distinct placements at the same write, even if you originally targeted different invocations ([ADR 0090](../adr/0090-reference-rules-search.md)).
3. Candidates run breadth first, calls in trace order and, at each call, `fail`, `timeout`, `response_loss`, `defer`, the offered kinds in ordinal order, then the definition's other effects in its order, and in `v3alpha1` then its failures that last and outages in its order. A candidate that passes, with fewer than `depth` faults (1 to 16, default 2), is extended by the calls every one of its treatments made after its last fault unless it holds a fault tried `alone`. The search skips a set containing an earlier finding, or discards its result if it was already running in parallel. An incomplete prefix is not extended, so a smaller violating subset under it may not have run. At most `budget` candidates are recorded (1 to 10,000, default 256); `PERTURB_STOP=1` or the host stop predicate also stops admission.
4. `explore.json` lists each candidate's faults, verdict, treatment counts, issues and evidence, the numbers of the findings, the calls it did not explore, `complete` and the overall `verdict`. A candidate is a finding when a treatment failed with every fault fired and every declared `changed` check confirmed. In a `perturb.dev/v3alpha1` search, a candidate whose every treatment changed nothing, such as a `defer` on a call that no other call was waiting to overtake, is `ineffective`: neither a pass nor a gap, and not extended ([ADR 0040](../adr/0040-ineffective-placements.md)). A fault whose effect stayed `unknown`, because no adapter reported it, leaves its candidate `incomplete`; `treatments` counts its trials that passed, failed and missed a fault, so a finding that failed in 1 of 3 trials says so. A candidate's evidence holds the control and treatment rows, as in `run.json`, of the first trial that shows its verdict: for a pass, its first trial, so you can see how the agent recovered. `finding-N.json` is a definition that reproduces the N-th finding: commit it as a regression test, and it passes once the agent handles that fault.

   It is indented when it fits in the 64 KiB that `run` reads, and written without whitespace otherwise; a finding that does not fit even then is refused before any file is written ([ADR 0048](../adr/0048-search-record-bounds.md)). `explore.html` is a standalone report of the search with no network access: a fault map of calls by faults, the calls it did not explore, the evidence of every candidate with both traces, and the list of candidates in the order they ran; link to one with `#candidate-N`. It describes every check by its own fields and explains each issue: a violated or unevaluated check with its decision when it is a `count`, `permits` or `attested` check, and a missed or unexposed rule with the rule's text. Events are shown at their virtual time, and the report lists the effects the search placed, each failure that lasts and each outage among them.

   `junit.xml` is a JUnit suite for your test reporter ([ADR 0055](../adr/0055-search-reports.md)): a testcase `search`, then one failed testcase per finding, named by its faults, whose message names its `finding-N.json`. `search` fails when the control failed, and is an error that says why when the search cannot vouch for what it did not find: the control did not pass, no candidate ran or every one changed nothing, the budget, a stop or the size ended it, or candidates did not finish. So the suite fails exactly when the command exits 1 and holds an error whenever it exits 3. Writing an exploration replaces its files whole, removes finding files of an earlier exploration, and refuses a folder that holds `run.json`, `pool.json` or a semantic `explore.json` ([output folders](ci.md#output-folders)).

The exit code is 1 when there is a finding (or the control has a Failed arm), 3 when the control or a candidate is incomplete, no candidate passed (none ran, or every one changed nothing) or the search ended early, and 0 otherwise. An `ineffective` candidate alone does not make a search incomplete. `exploration.verdict` / `Exploration.Verdict` give the same word. A queue can be `complete` but empty: no call occurred in every control. An `unhandled` treatment with only part of a candidate's rules recorded counts as missed, not as a finding. It remains a failure of the run.

## Bound the proposals, not just the candidates

`--budget` limits the candidates that run. In a `perturb.dev/v3alpha1`
search, `--work N` limits the proposals examined (1 to 1,000,000, unlimited
by default). One proposal is an effect at a matching call in an allowed
phase. It costs one even if incompatible, a duplicate, a superset of a
finding or excluded by `alone`. A `varied` call is not a site and costs
none. This includes the drain: counting what remains after the search stops
running candidates. It does not limit an agent's calls or execution time.

```powershell
perturb explore experiments\explore\refund-gate.json --variant broken --depth 1 --work 6 --out first
perturb verify-search first\explore.json
perturb explore experiments\explore\refund-gate.json --variant broken --depth 1 --work 8 --parallel 8 --resume first\explore.json --out next
```

The first two commands exit 3. Six proposals ran only four candidates; a
lost response and a deferral cannot act on the initial read. The seventh
proposal loses the refund's reply **after commit**. The resumed search exits
1: the broken agent refunded twice. Try the same search from scratch with
`--variant fixed --work 8` and it exits 0, with one refund. A limit of seven
still finds the duplicate, but leaves one proposal unexamined, so the fixed
agent cannot pass at seven.

In code use `work=6` in Python, `work: 6` in C# or `{ ...options, work: 6 }`
in TypeScript. A resume inherits the recorded proposal limit unless you give
another. Use a total, not an increment: it must cover every proposal the
reader counted, including the earlier drain. Previously unrun sets can now
run; verified candidates do not run twice. A complete search returns itself.
`v1` and `semantic explore` refuse `--work`.

Read `halt` as the reason the search could not finish, not its verdict:
`budget` (candidates), `size` (the next candidate would exceed the record
limit), `work` (proposals) or `stop`. A finding still exits 1. A control
left undecided by an abort also says `stop` and reruns on resume. Other
controls that did not pass have no `halt`, nor does a complete search.
`verify-search` checks the reason as well as the boundary. An old cut
without the required reason must be run again.

## What a search covered

Explore a `perturb.dev/v3alpha1` definition and `explore.json` also states its boundary ([ADR 0025](../adr/0025-search-boundary.md)): how many fault sets were eligible, how many ran and with which verdicts (`ineffective` counts the placements that changed nothing), in how many every fault applied, and what the search left out by reason: `superset` (contains a finding), `budget` or `stopped` (left unrun), `size` (left because the next candidate would have taken `explore.json` past the 128 MiB a reader reads; that candidate ran but is not recorded, [ADR 0048](../adr/0048-search-record-bounds.md)), and, outside the eligible count, `incompatible` placements where an effect cannot act and `varied` calls. `explore.html` and the CLI print it; the omitted line adds `, N past the size limit` only when the size ended the search, and the first line then says so:

```text
  searched 2 of 9 eligible fault sets: 2 passed, 0 violation, 0 incomplete, 0 placements changed nothing; every fault applied in 2
  omitted 0 superset, 7 over budget, 0 stopped; not eligible: 3 incompatible placements, 0 varied calls
```

If `halt` is `work` or the record has `stoppedAt`, placement counts cover
**only the examined prefix**. `eligible == attempted` is not proof of
completion. `omitted` keeps the reason each known set did not run; it cannot
count unseen proposals. With `--budget 1 --work 3` on `refund-gate`, one candidate ran,
one was left by the candidate budget and one placement was incompatible.
The work limit interrupted the count, so the record says `halt: work`.

A stop during the drain interrupts it at the next proposal. A stop already
in force on entry allows at most the rest of the current 128-proposal page
to be counted, so lookahead cannot change the result. `stoppedAt` gives
the number examined when a stop truncated enumeration. It is an input to
replay, not proof of when the host stopped ([ADR 0086](../adr/0086-search-halt-and-work-budget.md)).

Verify an `explore.json` that someone else wrote before trusting its counts.

```powershell
perturb verify-search found\explore.json
```

```python
from pathlib import Path

from perturb.reporting import read_exploration

found = read_exploration(Path("found/explore.json"))
print(found.boundary.eligible, found.boundary.budget, found.complete)
```

```csharp
var found = Exploration.Parse(File.ReadAllBytes("found/explore.json"));
Console.WriteLine($"{found.Boundary!.Eligible} {found.Boundary.Budget} {found.Complete}");
```

The reader checks every candidate's evidence against its faults and verdict and rebuilds each frontier from every arm that made it: the definition's controls, stored as `boundary.baseline`, which must hold no treatment, or a passed candidate's treatments, its evidence and the later trials stored in `boundary.extended`. A `v3alpha1` record states which calls ran in a gather (`"gather": true`) and which committed, so the rebuilt sites, their `committed` and `concurrent` flags and the `varied` calls must be the ones the file lists. It then replays the search, and refuses the file (exit 2) unless the candidates are the fault sets it proposes in that order and the counts, `complete`, verdict and findings are the ones it derives. Otherwise it prints the findings and exits by the verdict, like `explore`. It refuses a `v1` `explore.json`, which has no boundary.

A `perturb.dev/v3alpha1` search also states what the host registered and what produced it ([ADR 0052](../adr/0052-what-a-record-registered.md)): `registered` lists each operation with its capability and each custom kind with its phase, and `manifest` holds the `perturb.*` entries and yours. Pass the model, prompt or commit as you would to `run`: `explore(..., manifest={"model": "gpt-5.4-nano"})`, `runner.ExploreAsync(..., manifest: ...)`, `explore(..., { manifest })` or `perturb explore ... --manifest model=gpt-5.4-nano`; a `v1` exploration records neither and refuses a manifest. The reader holds every event and listed call to the registrations, so an operation renamed anywhere in the file, or a listed call whose capability differs from its registration, is refused.

What it cannot check: the kinds each call's adapter offered are a declaration of the host, which no record shows; a file edited to misstate them can drop placements, and findings with them, and still verify ([#42](https://github.com/yoichiozaki/perturb/issues/42)). Agents are not registered, so an agent renamed alike in every event still verifies ([#71](https://github.com/yoichiozaki/perturb/issues/71)). A reader checks that a file agrees with itself, so one whose records were edited consistently still verifies. `verify-search` catches inconsistent summaries and disagreeing writers, not a forger who controls the file; it authenticates nothing. It also refuses counts no run shows: more passed and failed treatments than exposed ones, an issue that names a check or rule the candidate lacks, issues in another order than the first trial shows them, and, with one trial, counts other than its evidence's. The later trials make `explore.json` larger: about 2 × `trials` rows for each extended candidate. A `v3alpha1` search writes `explore.json` without whitespace and stops before it would exceed the 128 MiB that readers accept, so a wide search with many trials ends with `complete: false` and `omitted.size` rather than a file no reader opens.

Check safety rules, such as "at most one refund", rather than liveness rules such as "a refund happens", which fail under every fault that rightly ends in a handoff. An agent whose model varies is explored only at the calls every trial made ([ADR 0010](../adr/0010-exploring-agents-that-vary.md)). Give such an agent several `trials` and inspect `varied`. Always run the original definition separately: a search does not judge the original treatments. Only a `v3alpha1` search tries a second effect on the same call, and only in a later phase after the first effect let that call continue in every treatment ([ADR 0066](../adr/0066-redelivery-and-same-site-placement.md)). See [the search boundary](../architecture/domain.md#search-is-not-a-proof-of-completeness).

## Try some faults alone

Some operations end or reshape a turn whenever they fail, such as a model that an adapter observes. Combining their faults with others multiplies the search and finds nothing new. Name them with `alone` ([ADR 0054](../adr/0054-operations-tried-alone.md)). The search then tries each of their faults by itself, at the control's calls. It never adds one to another fault and never extends a candidate that holds one, while it still combines the rest. Only a `perturb.dev/v3alpha1` search takes them, and each name must be registered.

```powershell
perturb explore experiments\stock\hold.json --depth 2 --alone stock --out held
```

```python
found = await explore(plan, workload, target=plan.target, operations=ops, depth=2, alone=["stock"])
```

```csharp
var found = await runner.ExploreAsync(plan, depth: 2, alone: ["stock"]);
```

```typescript
const found = await explore(plan, scenario, { target: plan.target, operations, depth: 2, alone: ["stock"] });
```

`boundary.alone` lists the names, and `omitted.alone` counts the sets the search left out for them, outside `eligible`. The CLI adds that count to the omitted line:

```text
last-unit-hold fixed explored 22 candidates of up to 2 faults: passed, 0 findings
  searched 22 of 22 eligible fault sets: 19 passed, 0 violation, 0 incomplete, 3 placements changed nothing; every fault applied in 19
  omitted 0 superset, 0 over budget, 0 stopped; not eligible: 6 incompatible placements, 0 varied calls, 12 combining a fault on stock with another
```

Without `--alone stock` the same search runs 55 candidates. The 12 sets it counts would add a stock fault to a candidate that passed; the sets that would extend a candidate holding a stock fault are not counted, as those past the depth are not. A reader replays the search with the stated names, and refuses a list that is not registered names, each once, in ordinal order.

## Compare two searches in a pull request

`explore` fails while any finding remains, so a team that has known findings cannot gate every pull request on it. `compare-search` fails only on what the change introduced ([ADR 0039](../adr/0039-search-comparison.md)): it compares a baseline search with the pull request's search of the same `perturb.dev/v3alpha1` definition.

```powershell
perturb explore experiments\explore\refund-gate.json --variant fixed --out base
perturb explore experiments\explore\refund-gate.json --variant broken --out after
perturb compare-search base\explore.json after\explore.json --out changes
```

```text
refund-gate fixed to broken: violation; 1 new, 0 persisting, 0 moved, 0 masked, 0 unsearched, 0 fixed, 0 unresolved, 0 lost
  new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1
changes\changes.json
```

A fault set is exact: the operation, kind, agent, invocation, and `ms` or `value` of each fault. Each finding of the later search is one of five kinds ([#53](https://github.com/yoichiozaki/perturb/issues/53), [#87](https://github.com/yoichiozaki/perturb/issues/87)):

- `persisting` when the same fault set violated before and breaks no check (`check-N` or `unhandled`) it did not break then. One that breaks another check is `new`.
- `moved` when an eligible earlier finding corresponds to the later one through one alignment of the control calls, without breaking an additional check; see below.
- `masked` when the baseline did not run the set because it contains baseline findings, which `by` numbers: a search skips every superset of a finding, so fixing `{A}` lets the later search run `{A, B}` for the first time. It does not fail the gate.
- `unsearched` when the baseline could not have covered the set: it has more faults than the baseline's `--depth`, a custom kind the baseline did not register, the baseline was cut by its budget or a stop, or a baseline candidate inside the set did not finish.
- `new` otherwise.

A finding of the baseline is `fixed` when the same fault set passes later and `unresolved` when it did not run, did not finish or changed nothing, unless a moved finding claimed it; an unresolved finding is reported, never counted as fixed. A call the baseline placed faults on is `lost` when the later search made it in only some trials, so it explored it no more; a call the agent no longer makes at all is not lost, and its findings are unresolved unless claimed by a moved finding. The exit code is 1 for a new finding or a violated later control. It is 3 when the comparison cannot vouch for what it did not find: the later control did not pass, the later search ran nothing, every candidate changed nothing, a budget or stop cut it, or a candidate did not finish with evidence; a masked finding broke a check none of its baseline findings broke; a finding was unsearched; or a call was lost. Otherwise it is 0. A placement that changed nothing is no reason by itself. A persisting, moved or masked finding does not fail the gate; the baseline's own search still reports it.

```powershell
perturb explore experiments\compare\canary-rollout.json --variant broken --out base
perturb explore experiments\compare\canary-rollout.json --variant fixed --out after
perturb compare-search base\explore.json after\explore.json --out changes
```

```text
canary-rollout broken to fixed: incomplete; 0 new, 0 persisting, 0 moved, 4 masked, 0 unsearched, 2 fixed, 0 unresolved, 1 lost
  masked finding-1: fail on notify #1 by agent then fail on notify #2 by agent (by finding-1 before): check-1
  masked finding-2: fail on notify #1 by agent then timeout on notify #2 by agent (by finding-1 before): check-1
  masked finding-3: timeout on notify #1 by agent then fail on notify #2 by agent (by finding-2 before): check-1
  masked finding-4: timeout on notify #1 by agent then timeout on notify #2 by agent (by finding-2 before): check-1
  fixed: fail on notify #1 by agent (finding-1 before)
  fixed: timeout on notify #1 by agent (finding-2 before)
  lost: issue_refund #1 by agent (made in only 1 later trial)
  1 call that the earlier search covered now varies
changes\changes.json
```

The fixed agent retries a failed notification once, so two failures in a row are the broken agent's finding, masked; it also sends every second refund to a new payments API, so the baseline's faults on `issue_refund` no longer run. With one trial ([`canary.json`](../../experiments/compare/canary.json)) nothing varies and the comparison passes.

`changes.json` ([schema](../../spec/changes.schema.json)) lists both sides, with their depth, candidate budget and any `work` and `halt`, and every change; `changes.xml` is a JUnit suite with one testcase per change, so a new finding shows as a failed test, a persisting, moved, masked or unresolved one as a skipped test, and an unsearched finding or a lost call as an error. `changes.html` is a standalone page for the reviewer: the verdict, both sides, and the lines the command prints, grouped by what they state ([ADR 0055](../adr/0055-search-reports.md)). Both inputs are verified as `verify-search` verifies them, and the designs must be equal apart from the hypothesis, so a baseline edited inconsistently or taken from another definition is refused (exit 2); a consistent edit still verifies, so protect the baseline file by review. A `v1` search is refused. The output folder must not hold `run.json`, `pool.json` or `explore.json`.

`changes.json` also names what the two hosts registered and recorded differently, and neither decides the verdict: `registered` lists the operations and kinds the later search registered that the baseline did not (`added`) and the reverse (`removed`), and `manifest` lists your manifest entries whose values differ; the `perturb.*` entries describe the SDK, so a baseline written by another runtime compares the same. The lines after the reasons say the same:

```text
  registered: added operation audit (call)
  manifest model: gpt-5.4-nano to gpt-5.4-mini
```

Two searches that find the same thing with different models compare as `passed` and name both models.

```python
from pathlib import Path

from perturb.reporting import read_exploration, report_search_comparison, search_lines

change = report_search_comparison(
    read_exploration(Path("base/explore.json")),
    read_exploration(Path("after/explore.json")),
    Path("changes"),
)
print("\n".join(search_lines(change)), change["verdict"])
```

```csharp
var change = Reports.WriteSearchComparison(
    Exploration.Parse(File.ReadAllBytes("base/explore.json")),
    Exploration.Parse(File.ReadAllBytes("after/explore.json")),
    "changes");
Console.WriteLine($"{string.Join('\n', change.Lines())} {change.ExitCode}");
```

```typescript
import { readExploration, reportSearchComparison, searchLines } from "perturb-agents";

const change = reportSearchComparison(
  readExploration("base/explore.json"),
  readExploration("after/explore.json"),
  "changes",
);
console.log(searchLines(change).join("\n"), change.verdict);
```

`compare_searches` / `SearchComparison.Compute` / `compareSearches` compute the same comparison without writing. In CI, keep the baseline where a reviewer can see it change, for example a committed `explore.json` that a pull request updates on purpose, publish `changes.xml` with your test reporter, and upload `changes.html` for the reviewer:

```yaml
- name: Explore the agent
  run: perturb explore experiments/explore/refund-gate.json --variant fixed --out after
  continue-on-error: true
- name: Gate on new findings only
  run: perturb compare-search baseline/explore.json after/explore.json --out changes
- name: Publish the comparison
  if: always()
  uses: actions/upload-artifact@v4
  with:
    name: perturb-changes
    path: changes
```

`explore` exits 1 while a known finding remains, which is why its step may continue; `compare-search` is the gate. Fault sets are exact, and an invocation counts one agent's calls of one operation from the start of the run.

When a change inserts or removes calls, exact fault sets can no longer match even though the same finding moved. With a boundary on both searches, the comparison first gives exact earlier findings priority; an earlier passed candidate alone does not prevent a move. Each control call sequence contains `(operation, agent)` for every `kind=call` event of the first control trial in `boundary.baseline`, in event order. Any longest-common-subsequence alignment may establish correspondence, but one alignment must cover all faults of the earlier and later findings. Later findings claim earlier findings one at a time, in BEFORE finding order; each claim uses the smallest eligible invocation tuple in the later candidate's existing fault order. The later broken checks must be a subset of the earlier broken checks. The moved finding is reported separately under `moved`, with the later finding and faults plus `earlier.finding` and `earlier.faults`; it remains persisting and does not fail the gate. There is no moved finding without a boundary on both searches. A finding that breaks an additional check is not moved and follows the remaining classification rules. The `identity-precedence` vector shows that an earlier finding matched by exact identity cannot also be claimed by a move, so a shifted later finding with no unclaimed earlier finding is new regardless of its checks; the comparison exits 1.

A change that removes a call without a corresponding move leaves the old fault set unrun, which is unresolved. Read fixed and unresolved findings next to the new ones.
