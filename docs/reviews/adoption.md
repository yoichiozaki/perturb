# Adoption review log

The [adoption track](../../ROADMAP.md#adoption--attach-the-agent-you-already-have) makes Perturb usable on an agent that a team already runs. Each slice records its decisions, measurements, findings, review, negative controls, open risks, commands and qualification here.

## Slice 1: attach an existing agent

**Decisions.**
- [ADR 0037](../adr/0037-attach-an-existing-agent.md): the harness takes the production factory, a fresh environment per arm and the request handler. Rules measure the environment; goals judge controls only. A tool's kind comes from a commit probe, `reads`, a stale fixture, `calls` or the framework's metadata, in that order, and otherwise it is an opaque call.
- The search runs in two stages: every fault alone at every operation, seams included, and then tool faults combined with the budget left, while the seams pass through. A fault set is reported once across the stages, and findings are grouped by the rules they broke, the operation of their last fault and whether a fault went unhandled.
- Python wires the model and plain tools with the adapter functions `wire_model` and `wire_tools`, because the core may not import adapters and Python has no extension methods; its Agent Framework driver adds middleware through the core's `instrument` hook. C# wires inside the factory: `wiring.Model` (in `Perturb.Adapters`), `wiring.Chat` (a `FunctionInvokingChatClient` subclass in `Perturb.Extensions.AI`) and the core `wiring.Tool`.
- C# discovery sends one request, which the chat client stops before the model; Python reads the agent's tools without a request.
- Both scripted models decode a tool result that is a JSON string literal.

**Measured.**
- Reference application A, offline: naive 17 findings in 4 groups (55 and 94 candidates), guarded 3 in 1 group (55 and 113), enforced none (55 and 113). Python and C# print the same summaries byte for byte.
- The Perturb side of each reference suite: 51 non-blank lines of Python and 35 of C#, with no line in the application.
- The seven reference tests take about 4 s in C# and 38 s in Python.

**Found.**
- String tool results reached the C# model as JSON and the Python model raw, so one script took different paths. Both scripted models now decode them.
- The C# reference host did not retry an injected timeout, because it excluded `OperationCanceledException` by type. It now filters on the caller's token, and the guide says so.
- The fitness gate refused a Python core that imported adapters, and the API gate refused the extension's reference to `Microsoft.Extensions.Logging.Abstractions`, which `FunctionInvokingChatClient`'s constructor names. The first moved the wiring into adapter functions; the second is allowed with its reason, since Microsoft.Extensions.AI depends on that package.
- The Agent Framework driver's `TypeVar` `E` was recorded in the API snapshot as a public constant; it is `EnvT` now.

**Review.** A code review of the staged slice found two issues, both fixed:
- C# accepted a count rule with neither `atMost` nor `atLeast`. It checked such a rule as "at least 1", so "a customer is charged at most once" passed with two charges, while Python ended the arm as Infrastructure Error. C# now refuses the unbounded count in the same way, and a count of 2 is a test case in both SDKs.
- The summary named an injected fault that escaped the agent by its exception type, `Injected` in Python and `InjectedFault` in C#. Both now print `error: injected fault`, and both SDKs test it.

**Negative controls.**
- 7 Python controls on `harness.py`: a seam faulted in every stage, an agent reused across arms, a fault set reported twice, groups that ignore an unhandled fault, a second stage with the whole budget, goals judging treatments, and an unbounded count accepted as a predicate.
- 4 adapter controls with the selector `harness`: the driver's kind routing and tool offer, the scripted model's decoding and the model wiring in a stage that leaves the model out.
- 8 C# controls on `Harness.cs`, `HarnessReports.cs` and `ScriptedModel.cs`, the counterparts of the Python ones and of the decoding.
- 4 controls in `CHAT_DOTNET`: discovery that reaches the model, an unknown tool that runs instead of ending the arm, a tool offer without descriptions and schemas, and the model wiring.
- All 23 are caught, each run on its own. That makes 435 in total (225 Python, 210 C#).

**Open risks.**
- Only the model and function tools are wired. An MCP tool, an A2A call or a second agent runs unobserved, or ends the arm as Infrastructure Error if it reaches a tool that was not offered.
- C# discovery runs whatever the host does before its first model request once outside any arm.
- A group can hold findings with different causes; the summary says so.

**Commands.**

```sh
python -m pytest -q python/tests/test_harness.py                                       # with PYTHONPATH=python
python -m pytest -q integrations/agents/test_adapters.py -k harness                   # with PYTHONPATH=python;integrations/agents
python -m pytest -q reference/support/python/tests    # with PYTHONPATH=python;reference/support/python;reference/support/python/tests
dotnet test dotnet/Perturb.Tests -c Release --filter "FullyQualifiedName~Perturb.Tests.HarnessTests"
dotnet test dotnet/Perturb.Extensions.AI.Tests -c Release --filter "FullyQualifiedName~HarnessTests"
dotnet test reference/support/dotnet/TelcoSupport.Tests
python conformance/fitness.py
python scripts/qualify.py            # in a fresh clone
```

**Qualification.** In a fresh clone of `251d611`, this slice with the first design of the parallel CI jobs, `python scripts/qualify.py` passed every gate in 2,429 s on Windows (.NET SDK 10.0.405, Python 3.13.17), about 48 minutes before; the mutation gate rejected 117 of 117 Python mutations and 182 of 182 C# ones, and the adapters' controls 108 of 108 Python, 24 of 24 C# HTTP and 4 of 4 C# chat wiring mutations. At `de736d3` the ten CI jobs ran every gate on Windows and Linux ([run 52236424569](https://github.com/yoichiozaki/perturb/actions/runs/52236424569)).

**Next acceptance test.** Reference application B (purchase approval) in both languages: the naive approver overspends after a lost approval reply, the guarded one after a stale budget read, and the enforced one passes, with identical summaries.

## Item 3, first part: build or adopt, and a gate for new findings

**Decisions.**
- [Build or adopt](../build-or-adopt.md) says, for each capability, how a team would build it with mocks, HTTP stubs, resilience policies, proxies and fake clocks; what makes that hard, with the tool's own documentation linked; what Perturb does; and when the tools alone are enough. It names seven agent chaos projects published in 2026 and seven questions to judge any of them by, Perturb included.
- Every pitfall about mocks is a passing test in [`samples/diy`](../../samples/diy/test_diy.py), run on a refund desk that imports nothing from Perturb, so the page cannot drift from what the code shows. `scripts/qualify.py` runs it in `checks` and `--quick`.
- [ADR 0039](../adr/0039-search-comparison.md): `compare-search` compares two verified `v3alpha1` searches of one definition and fails only on a new exact fault set. A known finding persists without failing, an earlier one is fixed only when its fault set ran and passed, and anything else is unresolved. It writes `changes.json` and a JUnit `changes.xml`, natively in all three runtimes.
- A `v1` search is refused, because its findings cannot be rederived and a baseline that can be edited is an allow-list for regressions.

**Measured.** [`refund-gate`](../../experiments/explore/refund-gate.json):

| Comparison | Verdict | Exit code |
|---|---|---|
| fixed to broken | `violation`, 1 new | 1 |
| broken to fixed | `passed`, 1 fixed | 0 |
| broken to broken | `passed`, 1 persisting | 0 |
| broken to a search cut at budget 2 | `incomplete`, 1 unresolved | 3 |

The three command lines print the same lines and write the same bytes. `samples/diy` runs in 0.24 s.

**Found.**
- Switching every writer to one list of derived files made two older TypeScript mutation controls point at text that no longer existed. The rescan of all 878 targets caught them, and they now point at the new text.
- The first Python draft exported the list of derived files as a public constant, which TypeScript and C# keep private. It is private now, and the API snapshot only adds the comparison's members.
- Restoring a mutated file with Python's `write_text` on Windows turned its line endings into CRLF. The files were normalized back to LF before staging.

**Review.** A code review of the staged change found no difference between the three implementations, their command lines, stale-file lists, tests or conformance check, and one error in the documentation. The guide, the known limitations and ADR 0039 said that a call added before the failing one makes the old finding unresolved. An invocation counts one agent's calls of one operation from the start of the run, so the old fault set then names the added call and runs. It reads as fixed when that call recovers, beside the same failure as new, and the gate still fails on the new one. Only a removed call leaves it unresolved. The documents now say so, and advise reading fixed and unresolved findings next to new ones.

**Negative controls.** 27 new mutation controls, 9 per runtime, each applied and run against the new tests on the workstation, all caught. They cover:
- a known finding counted as new;
- an unrun finding counted as fixed;
- a violated control that does not fail;
- a cut search reported as empty;
- a fault set without its kind;
- another definition accepted;
- an output folder holding `explore.json`;
- a new finding as a JUnit error;
- a stale `changes.json` kept.

The C# oracle test count rises to 590.

**Open risks.**
- Fault sets are exact. A call added before the failing one shifts the failure, so the old fault set can read as fixed beside a new finding, and a removed call leaves it unresolved.
- The attach harness writes `v1` stage searches, which the gate refuses.
- There is no HTML view of a comparison.
- The page's claims about other tools rest on their documentation as of 2026-12-29; only `unittest.mock` ran here.

**Commands.**

```sh
python -m pytest -q samples/diy python/tests/test_compare_search.py      # with PYTHONPATH=python
dotnet test dotnet/Perturb.Tests -c Release --filter "FullyQualifiedName~SearchComparisonTests"
node --test typescript/dist/test/compare-search.test.js                     # after npm run build
python conformance/compare.py                                                # in CI: verify_search_comparison
python scripts/qualify.py --quick
```

**Next acceptance test.** `v3alpha1` stage searches in the attach harness, so that `compare-search` gates reference application A from its naive to its guarded policy.

## Item 2: reference application B, purchase approval (#91)

**Decisions.**
- [`reference/approval`](../../reference/approval) is a buyer, an approver and a reservation service in Python, C# and TypeScript, none of which imports Perturb. The tests wrap the five tools in Perturb operations (three reads, two writes) and, inside each write, report what the service's append-only ledger gained as facts, in tens of minor units, so every fact names the call that posted it.
- The checks are the operators that exist: `permits` over budget, debit and credit units per cost center, `count` of reservations per request, and `reconciled` of debits to `reserve`. No new operator was needed.
- The stale balance is a `replace` on the second balance read with the label `opening`; the host's replacement returns the balance it read when the arm began. A settlement in the application reverses an overdraft, as a nightly settlement does, which is what lets the issue's negative control pass: the final balance is 30 whichever approver ran.
- TypeScript runs from its sources through Node.js type stripping, so the application has no build and no package of its own; `tsc` checks it against the built package's types.

**Measured.** The three languages print the same three summaries ([`expected`](../../reference/approval/expected)):

| Definition | `naive` | `guarded` | `enforced` |
|---|---|---|---|
| `approval` | violation: gross 140, `exhausted` and `excess` | violation: gross 140, `exhausted` and `excess` | passed: 70 once |
| `approval-loss` | violation: gross 140 | passed: 70 once | passed: 70 once |
| `approval-v1` | passed: balance 30, gross 140 | passed: balance 30, gross 140 | passed |

The nine runs write the same `run.json`, `stats.json`, `junit.xml` and `report.html` in the three languages apart from the manifest, and the three command lines replay each of the 27 records to its verdict's exit code (81 replays). The Python and TypeScript suites each take under a second.

**Found.**
- Two mutants survive these definitions and are not controls: the enforced approver reserving under a random key instead of the request's alias, and its reservation skipping the budget check. Within one approval, every retry reuses the first attempt's key unless the policy changes it, so the alias and the atomic check matter only across approvals, which no definition here runs.
- A C# control that drops the desk's settlement left the constructor's `tools` unread, which the compiler refuses; the control keeps the parameter read.
- Since #78 a `v3alpha1` fact names its call, and the proposal adapter test that compares a `v2` run's facts with a `v3alpha1` run's failed all 26 cases in CI; it now drops the call before comparing.

**Negative controls.** 21 mutation controls, 7 per language, each run on the workstation and caught: the service's key lookup, its budget check and its settlement's stop; the guarded approver's balance check; the new key of a naive or guarded retry; the pending decision that the status settles; and the desk's settlement.

**Open risks.**
- One purchase per arm. Two requests that race for one budget, which the enforced service's atomic check is for, wait for concurrent tasks in virtual time ([#81](https://github.com/yoichiozaki/perturb/issues/81)).
- The approver is code, not a model: the policies are its branches, not prompts.

**Commands.**

```sh
python -m pytest -q reference/approval/python/tests    # with PYTHONPATH=python;reference/approval/python;reference/approval/python/tests
dotnet test reference/approval/dotnet/PurchaseApproval.Tests
node --test reference/approval/typescript/test/approval.test.ts   # after npm run build --prefix typescript
python reference/approval/check.py                     # after building the Release CLI and the TypeScript package
```

**Next acceptance test.** Brownfield measurement: attach an agent written without Perturb in mind, and report the lines added, the time to the first finding and what its ordinary tests missed.
